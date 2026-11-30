from __future__ import annotations

import csv
import json
import math
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

# ── TTL 캐시 (quote / watchlist 등 분 단위로 바뀌는 데이터용) ────────────────
_TTL_STORE: dict[str, tuple[float, Any]] = {}
_QUOTE_TTL   = 300   # 5분 — 실시간 quote 갱신 주기
_WATCH_TTL   = 300   # 5분 — 관심종목 변경 감지


def _ttl_get(key: str, ttl: float) -> tuple[bool, Any]:
    """Returns (hit, value). hit=False if expired or missing."""
    entry = _TTL_STORE.get(key)
    if entry is None:
        return False, None
    ts, val = entry
    return (time.time() - ts < ttl), val


def _ttl_set(key: str, value: Any) -> None:
    _TTL_STORE[key] = (time.time(), value)

from fastapi import Body, Header, Query
from fastapi.routing import APIRoute

from app.services import runtime_limits


KR_NAME_FALLBACK: dict[str, str] = {
    "005930": "삼성전자",
    "009150": "삼성전기",
    "006340": "대원전선",
    "000660": "SK하이닉스",
    "005380": "현대차",
    "131970": "두산테스나",
    "222800": "심텍",
    "035420": "NAVER",
    "207940": "삼성바이오로직스",
    "000100": "유한양행",
    "058470": "리노공업",
    "006400": "삼성SDI",
    "196170": "알테오젠",
    "055550": "신한지주",
    "375500": "DL이앤씨",
    "086520": "에코프로",
    "214150": "클래시스",
    "267260": "HD현대일렉트릭",
    "001440": "대한전선",
    "003490": "대한항공",
    "373220": "LG에너지솔루션",
    "034020": "두산에너빌리티",
    "009540": "HD한국조선해양",
    "047810": "한국항공우주",
    "015760": "한국전력",
    "247540": "에코프로비엠",
    "090360": "로보스타",
    "403870": "HPSP",
    "005490": "POSCO홀딩스",
    "012330": "현대모비스",
    "042700": "한미반도체",
    "133690": "TIGER 미국나스닥100",
    "360750": "TIGER 미국S&P500",
    "381180": "TIGER 미국필라델피아반도체나스닥",
    "458730": "TIGER 미국배당다우존스",
}

US_NAME_FALLBACK: dict[str, str] = {
    "AAPL": "Apple",
    "MSFT": "Microsoft",
    "NVDA": "NVIDIA",
    "TSLA": "Tesla",
    "GOOGL": "Alphabet",
    "GOOG": "Alphabet",
    "AMZN": "Amazon",
    "META": "Meta Platforms",
    "AMD": "AMD",
    "AVGO": "Broadcom",
    "PLTR": "Palantir",
    "INTC": "Intel",
    "MU": "Micron",
    "RKLB": "Rocket Lab",
    "ASTS": "AST SpaceMobile",
    "AAOI": "Applied Optoelectronics",
    "SIMO": "Silicon Motion",
    "BMNR": "BitMine Immersion Technologies",
    "ABBV": "AbbVie Inc.",
    "ABNB": "Airbnb, Inc.",
    "UNH": "UnitedHealth Group Incorporated",
    "DIS": "The Walt Disney Company",
    "VRT": "Vertiv",
}

MODE_ALIASES = {
    "conservative": "conservative",
    "balanced": "balanced",
    "aggressive": "aggressive",
    "보수": "conservative",
    "균형": "balanced",
    "공격": "aggressive",
}

HORIZON_ALIASES = {
    "short": "short",
    "day": "short",
    "swing": "swing",
    "mid": "mid",
    "middle": "mid",
    "long": "mid",
    "단기": "short",
    "스윙": "swing",
    "중기": "mid",
}

MODE_LABEL = {"conservative": "보수", "balanced": "균형", "aggressive": "공격"}
HORIZON_LABEL = {"short": "단기", "swing": "스윙", "mid": "중기"}

SYMBOL_KEYS = [
    "symbol",
    "ticker",
    "code",
    "stock_code",
    "종목코드",
    "종목",
    "Symbol",
    "Ticker",
]

NAME_KEYS = [
    "name",
    "stock_name",
    "company_name",
    "companyName",
    "corp_name",
    "종목명",
    "기업명",
    "회사명",
    "Name",
    "Company",
]

PRICE_KEYS = [
    "currentPrice",
    "current_price",
    "last_price",
    "price",
    "close",
    "prev_close",
    "quote_fallback_price",
    "현재가",
    "실시간현재가",
]


@lru_cache(maxsize=1)
def _app_root() -> Path:
    here = Path(__file__).resolve()
    for parent in [here.parent, *here.parents]:
        if parent.name == "mone-web-app" and (parent / "backend").exists() and (parent / "frontend").exists():
            return parent
    for parent in [here.parent, *here.parents]:
        if (parent / "mone-web-app").exists():
            return parent / "mone-web-app"
    return here.parents[3]


@lru_cache(maxsize=1)
def _repo_root() -> Path:
    return _app_root().parent


@lru_cache(maxsize=1)
def _search_roots() -> list[Path]:
    app = _app_root()
    repo = _repo_root()
    candidates = [
        app,
        app / "data",
        app / "reports",
        repo,
        repo / "data",
        repo / "reports",
    ]
    out: list[Path] = []
    for path in candidates:
        if path.exists() and path not in out:
            out.append(path)
    return out


@lru_cache(maxsize=4096)
def _safe_rel(path: Path) -> str:
    for root in _search_roots():
        try:
            return str(path.relative_to(root))
        except Exception:
            pass
    return str(path)


def _many(*patterns: str, max_files: int = 300) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for root in _search_roots():
        for pattern in patterns:
            try:
                for path in root.glob(pattern):
                    if path.is_file() and path.stat().st_size > 0 and path not in seen:
                        seen.add(path)
                        found.append(path)
            except Exception:
                continue
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)[:max_files]


def _read_csv(path: Path | None, limit: int = 50000) -> list[dict[str, Any]]:
    if path is None or not path.exists() or not path.is_file() or path.stat().st_size <= 0:
        return []
    for enc in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
        try:
            rows: list[dict[str, Any]] = []
            with path.open("r", encoding=enc, newline="") as f:
                reader = csv.DictReader(f)
                if not reader.fieldnames:
                    return []
                for index, row in enumerate(reader):
                    item = {str(k): v for k, v in row.items() if k is not None}
                    item["_source_file"] = path.name
                    item["_source_path"] = _safe_rel(path)
                    rows.append(item)
                    if index + 1 >= limit:
                        break
            return rows
        except Exception:
            continue
    return []


def _sector_map_paths(market: str) -> list[Path]:
    market = _market_norm(market)
    return [
        _app_root() / "backend" / "app" / "sector_maps" / f"sector_map_{market}.csv",
        _repo_root() / "data" / f"sector_map_{market}.csv",
        _repo_root() / f"sector_map_{market}.csv",
    ]


@lru_cache(maxsize=8)
def _sector_rows(market: str) -> tuple[dict[str, str], ...]:
    market = _market_norm(market)
    if market == "all":
        rows: list[dict[str, str]] = []
        for mk in ("kr", "us"):
            rows.extend(_sector_rows(mk))
        return tuple(rows)

    for path in _sector_map_paths(market):
        rows: list[dict[str, str]] = []
        for row in _read_csv(path, 200000):
            row_market = _market_norm(row.get("market") or market)
            if row_market != market:
                continue
            sym = _symbol(row, market)
            sector = _text(row, ["sector", "sectorLabel"], "").strip()
            name = _text(row, ["name", "companyName", "company"], sym).strip()
            if not sym or not sector or sector.lower() in {"unknown", "other"}:
                continue
            rows.append({"symbol": sym, "name": name or sym, "market": market, "sector": sector})
        if rows:
            return tuple(rows)
    return tuple()


@lru_cache(maxsize=8)
def _sector_lookup(market: str) -> dict[str, str]:
    return {row["symbol"]: row["sector"] for row in _sector_rows(market)}


def _read_csv_tables(path: Path | None, limit: int = 50000) -> list[dict[str, Any]]:
    if path is None or not path.exists() or not path.is_file() or path.stat().st_size <= 0:
        return []
    for enc in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
        try:
            rows: list[dict[str, Any]] = []
            header: list[str] | None = None
            with path.open("r", encoding=enc, newline="") as f:
                reader = csv.reader(f)
                for raw in reader:
                    cells = [str(cell).lstrip("\ufeff").strip() for cell in raw]
                    if not any(cells):
                        continue
                    is_header = (
                        any(cell in {"symbol", "ticker", "code", "종목코드"} for cell in cells)
                        and any(cell in {"market", "시장"} for cell in cells)
                    )
                    if header is None or is_header:
                        header = cells
                        continue
                    item = {header[i]: cells[i] if i < len(cells) else "" for i in range(len(header))}
                    item["_source_file"] = path.name
                    item["_source_path"] = _safe_rel(path)
                    rows.append(item)
                    if len(rows) >= limit:
                        break
            return rows
        except Exception:
            continue
    return []


def _read_json(path: Path | None) -> Any:
    if path is None or not path.exists() or not path.is_file() or path.stat().st_size <= 0:
        return None
    for enc in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
        try:
            return json.loads(path.read_text(encoding=enc))
        except Exception:
            continue
    return None


def _text(row: dict[str, Any], keys: list[str], default: str = "") -> str:
    lower = {str(k).lower(): v for k, v in row.items()}
    for key in keys:
        if key in row and row[key] is not None and str(row[key]).strip():
            return str(row[key]).strip()
        low_key = key.lower()
        if low_key in lower and lower[low_key] is not None and str(lower[low_key]).strip():
            return str(lower[low_key]).strip()
    return default


def _num(value: Any, default: float = 0.0) -> float:
    try:
        raw = str(value if value is not None else "").strip()
        if not raw or raw.lower() in {"nan", "none", "null", "na", "-", "데이터 없음", "연결 필요"}:
            return default
        raw = raw.replace(",", "").replace("원", "").replace("$", "").replace("%", "").strip()
        multiplier = 1.0
        if "조" in raw:
            multiplier = 1_000_000_000_000.0
            raw = raw.replace("조", "")
        elif "억" in raw:
            multiplier = 100_000_000.0
            raw = raw.replace("억", "")
        elif "만" in raw:
            multiplier = 10_000.0
            raw = raw.replace("만", "")
        raw = re.sub(r"[^0-9.\-+]", "", raw)
        if not raw or raw in {"-", "+", "."}:
            return default
        parsed = float(raw) * multiplier
        return default if math.isnan(parsed) else parsed
    except Exception:
        return default


def _symbol_value(value: Any, market: str = "") -> str:
    text = str(value or "").strip().upper()
    if text.endswith(".0"):
        text = text[:-2]
    text = re.sub(r"\.(KS|KQ|KR)$", "", text)
    text = re.sub(r"[^0-9A-Z.\-]", "", text)
    if (market == "kr" or text.isdigit()) and text.isdigit() and len(text) < 6:
        text = text.zfill(6)
    return text


def _symbol(row: dict[str, Any], market: str = "") -> str:
    return _symbol_value(_text(row, SYMBOL_KEYS, ""), market)


def _market_norm(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"all", "전체"}:
        return "all"
    if raw in {"us", "usa", "nyse", "nasdaq", "amex", "미장"}:
        return "us"
    return "kr"


def _mode_norm(value: Any) -> str:
    return MODE_ALIASES.get(str(value or "").strip().lower(), "balanced")


def _horizon_norm(value: Any) -> str:
    return HORIZON_ALIASES.get(str(value or "").strip().lower(), "swing")


def _infer_market(symbol: str, explicit: Any = "") -> str:
    raw = str(explicit or "").strip().lower()
    if raw in {"kr", "kospi", "kosdaq", "korea", "국장"}:
        return "kr"
    if raw in {"us", "usa", "nyse", "nasdaq", "amex", "미장"}:
        return "us"
    return "kr" if re.fullmatch(r"\d{6}", symbol or "") else "us"


def _bad_name(value: Any, symbol: str) -> bool:
    text = str(value or "").strip()
    if not text:
        return True
    # Case-sensitive on purpose: a pipeline that copies the raw ticker into
    # the name column always copies it verbatim (same case as `symbol`, which
    # is itself always upper-cased). Comparing case-insensitively incorrectly
    # rejected real, informative names like "Dell" (symbol DELL) or "Cava"
    # (symbol CAVA) as if they were just the ticker repeated.
    if text == symbol:
        return True
    if text in {"-", "N/A", "UNKNOWN", "종목명 없음"}:
        return True
    return bool(re.search(r"[�]|援|蹂댁|誘몄|筌|醫|紐|쨌|\?\?\?", text))


def _fallback_name(symbol: str, market: str) -> str:
    if market == "kr":
        return KR_NAME_FALLBACK.get(symbol, symbol)
    return US_NAME_FALLBACK.get(symbol, symbol)


@lru_cache(maxsize=1)
def _build_name_map() -> dict[str, str]:
    names: dict[str, str] = {}
    for market in ("kr", "us"):
        for symbol, name in (KR_NAME_FALLBACK if market == "kr" else US_NAME_FALLBACK).items():
            names[f"{market}-{symbol}"] = name

    source_patterns = [
        "watchlist_kr.csv",
        "watchlist_us.csv",
        "watchlist_kr_growth.csv",
        "watchlist_us_growth.csv",
        "**/watchlist_kr.csv",
        "**/watchlist_us.csv",
        "**/watchlist_kr_growth.csv",
        "**/watchlist_us_growth.csv",
        "candidate_universe_kr.csv",
        "candidate_universe_us.csv",
        "symbol_master_kr_full.csv",
        "symbol_master_kr_extra.csv",
        "symbol_master_us_full.csv",
        "symbol_master_us_extra.csv",
        "data/symbol_master_kr_full.csv",
        "data/symbol_master_kr_extra.csv",
        "data/symbol_master_us_full.csv",
        "data/symbol_master_us_extra.csv",
        "**/candidate_universe_kr.csv",
        "**/candidate_universe_us.csv",
        "**/symbol_master_kr_full.csv",
        "**/symbol_master_kr_extra.csv",
        "**/symbol_master_us_full.csv",
        "**/symbol_master_us_extra.csv",
        "**/*symbol_snapshot*.csv",
        "**/*master_investors*.csv",
        "**/*company*.csv",
        "**/*fundamental*.csv",
        "**/*financial*.csv",
    ]
    for path in _many(*source_patterns, max_files=120):
        for row in _read_csv(path, 20000):
            market = _infer_market(_symbol(row), _text(row, ["market", "시장", "_market"], ""))
            symbol = _symbol(row, market)
            if not symbol:
                continue
            raw_name = _text(row, NAME_KEYS, "")
            if not _bad_name(raw_name, symbol):
                names.setdefault(f"{market}-{symbol}", raw_name)
    return names


def _display_name(row: dict[str, Any], symbol: str, market: str, names: dict[str, str]) -> str:
    raw = _text(row, NAME_KEYS, "")
    if not _bad_name(raw, symbol):
        return raw
    return names.get(f"{market}-{symbol}", _fallback_name(symbol, market))


def _normalize_name_key(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "").strip().lower())


def _name_to_symbol_map(names: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, name in names.items():
        try:
            market, symbol = key.split("-", 1)
        except ValueError:
            continue
        normalized = _normalize_name_key(name)
        if normalized:
            out[f"{market}:{normalized}"] = symbol
    return out


def _company_symbol(row: dict[str, Any], market: str, name_to_symbol: dict[str, str]) -> str:
    symbol = _symbol(row, market)
    if symbol:
        return symbol

    for key, value in row.items():
        lowered = str(key or "").lower()
        if "종목코드" in lowered or "단축코드" in lowered:
            symbol = _symbol_value(value, market)
            if symbol:
                return symbol
        if any(token in lowered for token in ("symbol", "ticker", "code", "종목코드", "단축코드")):
            symbol = _symbol_value(value, market)
            if symbol:
                return symbol

    for value in list(row.values())[:4]:
        symbol = _symbol_value(value, market)
        if market == "kr" and re.fullmatch(r"\d{6}", symbol):
            return symbol
        if market == "us" and re.fullmatch(r"[A-Z][A-Z.\-]{0,11}", symbol):
            return symbol

    for value in [_text(row, NAME_KEYS, ""), *list(row.values())[:4]]:
        normalized = _normalize_name_key(value)
        if not normalized:
            continue
        symbol = name_to_symbol.get(f"{market}:{normalized}")
        if symbol:
            return symbol
    return ""


def _price_text(value: Any, market: str) -> str:
    price = _num(value)
    if price <= 0:
        return "현재가 산출 필요"
    return f"${price:,.2f}" if market == "us" else f"{round(price):,}원"


def _optional_price_text(value: Any, market: str) -> str:
    price = _num(value)
    if price <= 0:
        return "-"
    return f"${price:,.2f}" if market == "us" else f"{round(price):,}원"


def _pct_text(value: Any) -> str:
    raw = str(value or "").strip()
    if raw.endswith("%"):
        return raw
    n = _num(raw)
    if 0 < n <= 1:
        n *= 100
    return f"{n:.1f}%" if n > 0 else "-"


def _signed_pct_text(value: Any) -> str:
    n = _num(value)
    if not n:
        return "0.00%"
    return f"{'+' if n > 0 else ''}{n:.2f}%"


def _index_ohlcv_quote(repo: Path, market: str, symbol: str) -> dict[str, Any]:
    symbol_key = str(symbol or "").upper().strip()
    if market == "kr" and symbol_key not in {"KOSPI", "KOSDAQ"}:
        return {}
    if market == "us" and symbol_key not in {"SPY", "QQQ", "SP500"}:
        return {}
    path = repo / "data" / "market" / "ohlcv" / f"{market}_{symbol_key}_daily.csv"
    rows = _read_csv(path, 2000)
    rows = [row for row in rows if _num(_text(row, ["close", "Close"], "")) > 0]
    if not rows:
        return {}
    rows.sort(key=lambda row: str(row.get("date") or row.get("Date") or ""))
    latest = rows[-1]
    prev = rows[-2] if len(rows) >= 2 else {}
    current = _num(_text(latest, ["close", "Close"], ""))
    prev_close = _num(_text(prev, ["close", "Close"], ""))
    change_pct = ((current - prev_close) / prev_close * 100) if current > 0 and prev_close > 0 else None
    return {
        "currentPrice": current,
        "currentPriceText": _price_text(current, market),
        "prevClose": prev_close if prev_close > 0 else None,
        "prevCloseText": _price_text(prev_close, market) if prev_close > 0 else "",
        "changePct": change_pct,
        "changePctText": _signed_pct_text(change_pct) if change_pct is not None else "",
        "priceSource": "index OHLCV",
        "priceTime": str(latest.get("date") or latest.get("Date") or ""),
        "dataStatus": "NORMAL",
    }


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _strategy_profile(mode: str) -> dict[str, float]:
    """
    전략별 기본 가격 프로파일.
    보수: 손절 짧고 목표 보수적 / 균형: 기본 / 공격: 손절 넓고 목표 크게
    """
    if mode == "conservative":
        # 손절 -3.0%, 목표 +6.0%, 확률 보정 -2.0
        return {"stop": 0.970, "target": 1.060, "prob": -2.0}
    if mode == "aggressive":
        # 손절 -9.0%, 목표 +20.0%, 확률 보정 +2.0
        return {"stop": 0.910, "target": 1.200, "prob": 2.0}
    # balanced: 손절 -5.5%, 목표 +13.0%
    return {"stop": 0.945, "target": 1.130, "prob": 0.0}


def _prob_number(value: Any, default: float = 0.0) -> float:
    n = _num(value, default)
    if 0 < n <= 1:
        n *= 100
    return _clamp(n)


def _symbol_jitter(symbol: str, scale: float = 0.35) -> float:
    seed = sum((idx + 1) * ord(ch) for idx, ch in enumerate(str(symbol or "")))
    return ((seed % 17) - 8) * scale


def _auto_probability(
    row: dict[str, Any],
    symbol: str,
    mode: str,
    horizon: str,
    current: float,
    entry: float,
    stop: float,
    target: float,
    raw_probability: float,
) -> float:
    raw_anchor = _clamp(raw_probability, 35.0, 72.0)
    base = 50.0 + ((raw_anchor - 50.0) * 0.35)

    rr_adj = 0.0
    if entry > 0 and stop > 0 and target > entry and entry > stop:
        rr = (target - entry) / max(entry - stop, 1e-9)
        rr_adj = _clamp((rr - 1.6) * 3.2, -5.0, 6.0)

    gap_adj = 0.0
    if current > 0 and entry > 0:
        gap_pct = abs(current - entry) / entry * 100.0
        gap_adj = _clamp(3.0 - gap_pct, -4.0, 3.0)

    score_adj = 0.0
    score = _num(_text(row, ["score", "finalScore", "riskScore", "opportunityScore", "confidence"], ""), 0.0)
    if score:
        if 0 < score <= 1:
            score *= 100.0
        score_adj = _clamp((score - 50.0) / 12.0, -4.0, 4.0)

    horizon_adj = {"short": -1.2, "swing": 0.0, "mid": 1.1, "long": 1.5}.get(horizon, 0.0)
    mode_adj = {"conservative": -1.0, "balanced": 0.0, "aggressive": 1.0}.get(mode, 0.0)
    probability = base + rr_adj + gap_adj + score_adj + horizon_adj + mode_adj + _symbol_jitter(symbol)
    return round(_clamp(probability, 45.0, 70.0), 1)


def _computed_append(fields: list[str], name: str) -> None:
    if name not in fields:
        fields.append(name)


def _direct_files(*relative_paths: str) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for root in _search_roots():
        for rel in relative_paths:
            path = root / rel
            if path.is_file() and path.stat().st_size > 0 and path not in seen:
                seen.add(path)
                found.append(path)
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


@lru_cache(maxsize=1)
def _build_name_map() -> dict[str, str]:
    names: dict[str, str] = {}
    for symbol, name in KR_NAME_FALLBACK.items():
        names[f"kr-{symbol}"] = name
    for symbol, name in US_NAME_FALLBACK.items():
        names[f"us-{symbol}"] = name

    for market in ("kr", "us"):
        for path in _direct_files(
            f"holdings_{market}.csv",
            f"watchlist_{market}.csv",
            f"watchlist_{market}_growth.csv",
            f"candidate_universe_{market}.csv",
            f"symbol_master_{market}_full.csv",
            f"symbol_master_{market}_extra.csv",
            f"data/watchlist_{market}.csv",
            f"data/watchlist_{market}_growth.csv",
            f"data/candidate_universe_{market}.csv",
            f"data/symbol_master_{market}_full.csv",
            f"data/symbol_master_{market}_extra.csv",
            f"reports/mone_v36_final_recommendations_{market}_balanced_swing.csv",
        ):
            for row in _read_csv(path, 50000):
                sym = _symbol(row, market)
                if not sym:
                    continue
                raw_name = _text(row, NAME_KEYS, "")
                if not _bad_name(raw_name, sym):
                    names.setdefault(f"{market}-{sym}", raw_name)
    return names


@lru_cache(maxsize=128)
def _build_recommendation_name_map(market: str, mode: str, horizon: str, _ver: int = 0) -> dict[str, str]:
    names: dict[str, str] = {}
    for symbol, name in KR_NAME_FALLBACK.items():
        names[f"kr-{symbol}"] = name
    for symbol, name in US_NAME_FALLBACK.items():
        names[f"us-{symbol}"] = name

    for item_market in ("kr", "us"):
        for path in _direct_files(
            f"holdings_{item_market}.csv",
            f"watchlist_{item_market}.csv",
            f"watchlist_{item_market}_growth.csv",
            f"data/watchlist_{item_market}.csv",
            f"reports/mone_v36_final_recommendations_{item_market}_balanced_swing.csv",
            # Richer name sources — consulted unconditionally (not just when the
            # exact mode/horizon recommendation file is missing), since a symbol
            # can appear with a placeholder/symbol-as-name row in the exact-match
            # recommendation CSV while a proper name already exists here.
            f"candidate_universe_{item_market}.csv",
            f"data/candidate_universe_{item_market}.csv",
            f"symbol_master_{item_market}_full.csv",
            f"symbol_master_{item_market}_extra.csv",
            f"data/symbol_master_{item_market}_full.csv",
            f"data/symbol_master_{item_market}_extra.csv",
        ):
            for row in _read_csv(path, 2000):
                sym = _symbol(row, item_market)
                if not sym:
                    continue
                raw_name = _text(row, NAME_KEYS, "")
                if not _bad_name(raw_name, sym):
                    names.setdefault(f"{item_market}-{sym}", raw_name)

    target_market = _market_norm(market)
    if target_market != "all":
        for path, _source_status in _recommendation_paths(target_market, _mode_norm(mode), _horizon_norm(horizon)):
            for row in _read_csv(path, 500):
                sym = _symbol(row, target_market)
                if not sym:
                    continue
                raw_name = _text(row, NAME_KEYS, "")
                if not _bad_name(raw_name, sym):
                    names.setdefault(f"{target_market}-{sym}", raw_name)
    return names


def _quote_files(market: str) -> list[Path]:
    return _direct_files(
        f"kis_current_price_{market}.csv",
        f"intraday_quote_snapshot_{market}.csv",
        f"data/kis_current_price_{market}.csv",
        f"data/intraday_quote_snapshot_{market}.csv",
        f"data/stockapp/kis_current_price_{market}.csv",
        f"data/stockapp/intraday_quote_snapshot_{market}.csv",
        f"data/stockapp/intraday_realtime_snapshot_{market}.csv",
        f"reports/kis_current_price_{market}.csv",
        f"reports/intraday_quote_snapshot_{market}.csv",
        f"reports/intraday_realtime_snapshot_{market}.csv",
    )


def _recommendation_paths(market: str, mode: str, horizon: str) -> list[tuple[Path, str]]:
    exact = _direct_files(
        f"reports/mone_v36_final_recommendations_{market}_{mode}_{horizon}.csv",
        f"mone_v36_final_recommendations_{market}_{mode}_{horizon}.csv",
    )
    if exact:
        return [(path, "MATCH") for path in exact]

    fallback = _direct_files(
        f"reports/mone_v36_final_recommendations_{market}_balanced_{horizon}.csv",
        f"reports/mone_v36_final_recommendations_{market}_{mode}_swing.csv",
        f"predictions.csv",
        f"reports/predictions.csv",
        f"reports/v93_action_cards_{market}.csv",
        f"v93_action_cards_{market}.csv",
        f"candidate_universe_{market}.csv",
        f"data/candidate_universe_{market}.csv",
    )
    return [(path, "FALLBACK") for path in fallback]


def _watch_symbols() -> set[str]:
    hit, val = _ttl_get("_watch_symbols", _WATCH_TTL)
    if hit:
        return val
    symbols: set[str] = set()
    for path in _direct_files(
        "watchlist_kr.csv",
        "watchlist_us.csv",
        "watchlist_kr_growth.csv",
        "watchlist_us_growth.csv",
        "data/watchlist_kr.csv",
        "data/watchlist_us.csv",
        "data/watchlist_kr_growth.csv",
        "data/watchlist_us_growth.csv",
    ):
        for row in _read_csv(path, 20000):
            sym = _symbol(row)
            if sym:
                symbols.add(sym)
    if symbols:
        result = {s for s in symbols if s}
        _ttl_set("_watch_symbols", result)
        return result

    for path in _direct_files("daily_watch_selection.json", "data/daily_watch_selection.json", "reports/daily_watch_selection.json"):
        payload = _read_json(path)
        values = payload.values() if isinstance(payload, dict) else payload if isinstance(payload, list) else []
        for value in values:
            if isinstance(value, dict):
                value = value.get("symbols") or value.get("items") or value.get("watchlist") or value.get("codes")
            if isinstance(value, list):
                for item in value:
                    symbols.add(_symbol(item) if isinstance(item, dict) else _symbol_value(item))
            elif isinstance(value, str):
                symbols.add(_symbol_value(value))
    result = {s for s in symbols if s}
    _ttl_set("_watch_symbols", result)
    return result


def _rows_from_paths(paths: list[Path], limit_per_file: int = 50000) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in paths:
        rows.extend(_read_csv(path, limit_per_file))
    return rows


def _quote_files(market: str) -> list[Path]:
    return _many(
        f"**/kis_current_price_{market}.csv",
        f"**/kis_current_price_{market}.json",
        f"**/intraday_quote_snapshot_{market}.csv",
        f"**/*quote*{market}*.csv",
        f"**/*price*{market}*.csv",
        max_files=80,
    )


def _quote_index(market: str) -> dict[str, dict[str, Any]]:
    key = f"_quote_index_{market}"
    hit, val = _ttl_get(key, _QUOTE_TTL)
    if hit:
        return val
    quotes: dict[str, dict[str, Any]] = {}
    for row in _rows_from_paths([p for p in _quote_files(market) if p.suffix.lower() == ".csv"], 50000):
        sym = _symbol(row, market)
        if sym and sym not in quotes:
            quotes[sym] = row
    _ttl_set(key, quotes)
    return quotes


@lru_cache(maxsize=1)
def _all_symbol_rows() -> tuple[dict[str, Any], ...]:
    rows: list[dict[str, Any]] = []
    for market in ("kr", "us"):
        for path in _direct_files(
            f"holdings_{market}.csv",
            f"watchlist_{market}.csv",
            f"watchlist_{market}_growth.csv",
            f"candidate_universe_{market}.csv",
            f"symbol_master_{market}_full.csv",
            f"symbol_master_{market}_extra.csv",
            f"data/watchlist_{market}.csv",
            f"data/watchlist_{market}_growth.csv",
            f"data/candidate_universe_{market}.csv",
            f"data/symbol_master_{market}_full.csv",
            f"data/symbol_master_{market}_extra.csv",
            f"data/stockapp/kis_current_price_{market}.csv",
            f"data/stockapp/intraday_quote_snapshot_{market}.csv",
            f"data/stockapp/intraday_realtime_snapshot_{market}.csv",
            f"reports/mone_v36_final_recommendations_{market}_balanced_swing.csv",
            f"reports/mone_v36_final_recommendations_{market}_balanced_short.csv",
            f"reports/mone_v36_final_recommendations_{market}_balanced_mid.csv",
            f"reports/mone_v36_final_recommendations_{market}_conservative_swing.csv",
            f"reports/mone_v36_final_recommendations_{market}_aggressive_swing.csv",
            f"reports/kis_current_price_{market}.csv",
            f"reports/intraday_quote_snapshot_{market}.csv",
            f"reports/intraday_realtime_snapshot_{market}.csv",
            f"reports/watchlist_{market}.csv",
            f"reports/watchlist_{market}_growth.csv",
            f"reports/candidate_universe_{market}.csv",
            f"reports/v93_company_integrated_{market}.csv",
            f"reports/v92_company_integrated_{market}.csv",
            f"reports/v81_company_summary_cards_{market}.csv",
        ):
            for row in _read_csv(path, 50000):
                row["_market"] = market
                rows.append(row)
        for path in _many(
            f"reports/v*_symbol_snapshot_{market}.csv",
            f"reports/v*_master_investors_{market}.csv",
            f"reports/mone_v36_final_recommendations_{market}_*.csv",
            max_files=300,
        ):
            for row in _read_csv(path, 50000):
                row["_market"] = market
                rows.append(row)
        for path in _many(f"data/market/ohlcv/{market}_*_daily.csv", max_files=5000):
            match = re.match(rf"{market}_(.+?)_daily\.csv$", path.name, re.IGNORECASE)
            if not match:
                continue
            symbol = _symbol_value(match.group(1), market)
            if not symbol:
                continue
            rows.append({
                "symbol": symbol,
                "name": _fallback_name(symbol, market),
                "_market": market,
                "_source_file": path.name,
                "_source_path": _safe_rel(path),
            })
    return tuple(rows)


def _extract_source_mode_horizon(path: Path, row: dict[str, Any]) -> tuple[str, str]:
    source = " ".join([
        path.name.lower(),
        _text(row, ["sourceMode", "mode", "strategy", "추천모드"], "").lower(),
        _text(row, ["sourceHorizon", "horizon", "term", "기간"], "").lower(),
    ])

    source_mode = ""
    for mode in ("conservative", "balanced", "aggressive"):
        if mode in source:
            source_mode = mode
            break
    if not source_mode:
        for label, mode in {"보수": "conservative", "균형": "balanced", "공격": "aggressive"}.items():
            if label in source:
                source_mode = mode
                break

    source_horizon = ""
    for horizon in ("short", "swing", "mid", "long"):
        if horizon in source:
            source_horizon = "mid" if horizon == "long" else horizon
            break
    if not source_horizon:
        for label, horizon in {"단기": "short", "스윙": "swing", "중기": "mid"}.items():
            if label in source:
                source_horizon = horizon
                break

    return source_mode, source_horizon


def _recommendation_paths(market: str, mode: str, horizon: str) -> list[tuple[Path, str]]:
    exact_patterns = [
        f"reports/mone_v36_final_recommendations_{market}_{mode}_{horizon}.csv",
        f"**/mone_v36_final_recommendations_{market}_{mode}_{horizon}.csv",
        f"**/*recommend*{market}*{mode}*{horizon}*.csv",
        f"**/*candidate*{market}*{mode}*{horizon}*.csv",
        f"**/*action*{market}*{mode}*{horizon}*.csv",
    ]
    exact = _many(*exact_patterns, max_files=80)
    if exact:
        return [(path, "MATCH") for path in exact]

    fallback_patterns = [
        f"**/*recommend*{market}*{mode}*.csv",
        f"**/*recommend*{market}*{horizon}*.csv",
        f"**/*candidate*{market}*{mode}*.csv",
        f"**/*candidate*{market}*{horizon}*.csv",
        f"**/*action*{market}*{mode}*.csv",
        f"**/*action*{market}*{horizon}*.csv",
        "predictions.csv",
        "**/predictions.csv",
        f"**/v93_action_cards_{market}.csv",
        f"**/candidate_universe_{market}.csv",
        f"candidate_universe_{market}.csv",
    ]
    return [(path, "FALLBACK") for path in _many(*fallback_patterns, max_files=120)]


@lru_cache(maxsize=4)
def _company_paths(market: str) -> tuple[Path, ...]:
    markets = ["kr", "us"] if market == "all" else [market]
    paths: list[Path] = []
    for item_market in markets:
        paths.extend(_direct_files(
            f"reports/v93_company_integrated_{item_market}.csv",
            f"reports/v92_company_integrated_{item_market}.csv",
            f"reports/v92_company_clean_{item_market}.csv",
            f"reports/v92_company_summary_cards_{item_market}.csv",
            f"reports/v92_company_cards_{item_market}.csv",
            f"reports/v92_financial_statement_{item_market}.csv",
            f"reports/v92_kpi_cards_{item_market}.csv",
            f"reports/v92_advanced_valuation_{item_market}.csv",
            f"reports/v91_company_integrated_{item_market}.csv",
            f"reports/v85_company_integrated_{item_market}.csv",
            f"reports/v84_company_integrated_{item_market}.csv",
            f"reports/v83_company_integrated_{item_market}.csv",
            f"reports/v82_company_integrated_{item_market}.csv",
            f"reports/v81_company_summary_cards_{item_market}.csv",
            f"reports/v81_company_cards_{item_market}.csv",
            f"reports/v81_financial_statement_{item_market}.csv",
            f"reports/v81_kpi_cards_{item_market}.csv",
            f"reports/v81_advanced_valuation_{item_market}.csv",
            f"reports/v80_company_cards_{item_market}.csv",
            f"reports/v80_financial_statement_{item_market}.csv",
            f"reports/v80_kpi_cards_{item_market}.csv",
            f"reports/v80_advanced_valuation_{item_market}.csv",
            f"reports/operational_financial_kpi_{item_market}.csv",
            f"data/fundamental/company_integrated_{item_market}.csv",
            f"data/fundamental/financial_statement_{item_market}.csv",
            f"data/fundamental/kpi_cards_{item_market}.csv",
            f"data/fundamental/valuation_{item_market}.csv",
        ))
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            unique.append(path)
    return tuple(unique)


def _field_value(row: dict[str, Any], keys: list[str]) -> float | None:
    raw = _text(row, keys, "")
    if not str(raw or "").strip() or str(raw).strip().lower() in {"nan", "none", "null", "na", "-", "데이터 없음", "연결 필요"}:
        return None
    return _num(raw)


def _missing_fields(item: dict[str, Any]) -> list[str]:
    fields = [
        ("EPS", item.get("eps")),
        ("PER", item.get("per")),
        ("PBR", item.get("pbr")),
        ("ROE", item.get("roe")),
        ("매출", item.get("revenue")),
        ("영업이익", item.get("operatingProfit")),
        ("순이익", item.get("netIncome")),
        ("부채비율", item.get("debtRatio")),
    ]
    return [name for name, value in fields if not value]


@lru_cache(maxsize=128)

def _symbols_payload_cached(market: str, q: str, watch_only: bool, limit: int) -> dict[str, Any]:
    market = _market_norm(market)
    limit = max(1, min(int(limit or 300), 10000))
    names = _build_name_map()
    watch = _watch_symbols()
    query_raw = str(q or "").strip()
    query = query_raw.lower()
    query_compact = re.sub(r"\s+", "", query)
    query_digits = re.sub(r"\D", "", query)
    seen: set[str] = set()
    all_items: list[dict[str, Any]] = []
    quote_indexes = {"kr": _quote_index("kr"), "us": _quote_index("us")}

    def _compact(value: Any) -> str:
        return re.sub(r"\s+", "", str(value or "").strip().lower())

    def _match(symbol: str, name: str) -> bool:
        if not query:
            return True
        sym_lower = symbol.lower()
        name_lower = str(name or "").lower()
        name_compact = _compact(name)
        if query in sym_lower or query in name_lower:
            return True
        if query_compact and query_compact in name_compact:
            return True
        if query_digits and query_digits in re.sub(r"\D", "", symbol):
            return True
        return False

    def _score(item: dict[str, Any]) -> tuple[int, int, int, int, str, str]:
        symbol = str(item.get("symbol") or "")
        name = str(item.get("name") or "")
        symbol_lower = symbol.lower()
        name_lower = name.lower()
        name_compact = _compact(name)
        symbol_digits = re.sub(r"\D", "", symbol)
        exact_symbol = bool(query and symbol_lower == query) or bool(query_digits and symbol_digits == query_digits)
        exact_name = bool(query and name_lower == query) or bool(query_compact and name_compact == query_compact)
        starts_name = bool(query and name_lower.startswith(query)) or bool(query_compact and name_compact.startswith(query_compact))
        has_price = bool(item.get("currentPrice"))
        return (
            0 if exact_symbol else 1,
            0 if exact_name else 1,
            0 if starts_name else 1,
            0 if has_price else 1,
            str(item.get("market") or ""),
            symbol,
        )

    for row in _all_symbol_rows():
        item_market = _infer_market(str(_text(row, ["symbol", "ticker", "code", "종목코드"], "")), _text(row, ["market", "시장", "_market"], ""))
        sym = _symbol(row, item_market)
        item_market = _infer_market(sym, _text(row, ["market", "시장", "_market"], item_market))
        sym = _symbol(row, item_market)
        if not sym:
            continue
        key = f"{item_market}-{sym}"
        if key in seen:
            continue
        if market != "all" and item_market != market:
            continue

        name = _display_name(row, sym, item_market, names)
        if watch_only and sym not in watch:
            continue
        if not _match(sym, name):
            continue

        quote = quote_indexes.get(item_market, {}).get(sym, {})
        current = _num(_text(quote, PRICE_KEYS, ""))
        seen.add(key)

        source_file = _text(row, ["_source_file", "sourceFile", "source"], "")
        price_source = _text(quote, ["priceSource", "source", "price_source", "_source_file"], "")
        price_time = _text(quote, ["priceTime", "priceSourceDate", "updated_at", "timestamp", "quoteTimestamp"], "")
        prev_close = _num(_text(quote, ["prevClose", "previousClose", "basePrice", "stck_prdy_clpr", "전일종가", "기준가"], ""))
        change_pct = _num(_text(quote, ["changePct", "changeRate", "prdy_ctrt", "등락률"], ""))

        if not change_pct and current > 0 and prev_close > 0:
            change_pct = (current - prev_close) / prev_close * 100

        data_status = "NORMAL" if current > 0 else "PRICE_PENDING"

        item = {
            "id": key,
            "symbol": sym,
            "name": name,
            "market": item_market,
            "label": f"{name} {sym}",
            "isWatch": sym in watch,
            "source": source_file,
            "currentPrice": current if current > 0 else None,
            "currentPriceText": _price_text(current, item_market) if current > 0 else "",
            "prevClose": prev_close if prev_close > 0 else None,
            "prevCloseText": _price_text(prev_close, item_market) if prev_close > 0 else "",
            "changePct": change_pct if change_pct else None,
            "changePctText": f"{'+' if change_pct > 0 else ''}{change_pct:.2f}%" if change_pct else "",
            "priceSource": price_source,
            "priceTime": price_time,
            "dataStatus": data_status,
        }
        index_quote = _index_ohlcv_quote(_repo_root(), item_market, sym)
        if index_quote:
            item.update(index_quote)
        all_items.append(item)

    all_items.sort(key=_score)
    items = all_items[:limit]
    return {
        "status": "OK" if items else "NO_DATA",
        "routeVersion": "symbols-full-master-general-v3",
        "market": market,
        "query": q,
        "count": len(items),
        "totalCount": len(all_items),
        "watchCount": len(watch),
        "items": items,
    }

def _symbols_payload(market: str, q: str, watch_only: bool, limit: int) -> dict[str, Any]:
    market_key = _market_norm(market)
    query_key = str(q or "").strip().lower()
    limit_key = max(1, min(int(limit or 300), 10000))
    payload = _symbols_payload_cached(market_key, query_key, bool(watch_only), limit_key)
    return json.loads(json.dumps(payload, ensure_ascii=False))


def _merge_company_item(base_item: dict[str, Any], row_item: dict[str, Any]) -> dict[str, Any]:
    """Fill missing financial fields from another CSV row for the same market+symbol."""
    out = dict(base_item)
    for key in (
        "eps", "per", "pbr", "roe", "revenue", "operatingProfit",
        "netIncome", "debtRatio", "fundamentalScore", "flowScore",
    ):
        if not out.get(key) and row_item.get(key):
            out[key] = row_item[key]

    sources = list(out.get("sourceFiles") or [])
    source = row_item.get("source")
    if source and source not in sources:
        sources.append(source)
    out["sourceFiles"] = sources
    out["source"] = ", ".join(sources[:3]) if sources else out.get("source", "")
    out["matchedRows"] = int(out.get("matchedRows") or 0) + int(row_item.get("matchedRows") or 0)
    return out


def _company_row_item(row: dict[str, Any], sym: str, name: str, item_market: str, path: Path) -> dict[str, Any]:
    item = {
        "id": f"company-{item_market}-{sym}",
        "symbol": sym,
        "name": name,
        "market": item_market,
        "eps": _field_value(row, ["EPS", "eps", "주당순이익", "earningsPerShare", "basicEps"]),
        "per": _field_value(row, ["PER", "per", "pe", "trailingPE", "forwardPE", "주가수익비율"]),
        "pbr": _field_value(row, ["PBR", "pbr", "pb", "priceToBook", "주가순자산비율"]),
        "roe": _field_value(row, ["ROE", "roe", "returnOnEquity", "자기자본이익률"]),
        "revenue": _field_value(row, ["revenue", "sales", "totalRevenue", "매출", "매출액"]),
        "operatingProfit": _field_value(row, ["operatingProfit", "operating_profit", "operatingIncome", "영업이익"]),
        "netIncome": _field_value(row, ["netIncome", "net_income", "profit", "순이익", "당기순이익"]),
        "debtRatio": _field_value(row, ["debtRatio", "debt_ratio", "debtToEquity", "부채비율"]),
        "fundamentalScore": _field_value(row, ["fundamentalScore", "fundamental_score", "score", "종합점수", "펀더멘털점수"]),
        "flowScore": _field_value(row, ["flowScore", "flow_score", "수급점수"]),
        "source": path.name,
        "sourceFiles": [path.name],
        "matchedRows": 1,
    }
    for target, keys in {
        "eps": ["EPS", "eps", "주당순이익"],
        "per": ["PER", "per", "pe", "trailingPE", "forwardPE", "주가수익비율", "PER표시"],
        "pbr": ["PBR", "pbr", "pb", "priceToBook", "주가순자산비율", "PBR표시"],
        "roe": ["ROE", "roe", "returnOnEquity", "자기자본이익률", "ROE표시"],
        "revenue": ["revenue", "sales", "totalRevenue", "매출", "매출액", "매출표시"],
        "operatingProfit": ["operatingProfit", "operating_profit", "operatingIncome", "영업이익", "영업이익률", "영업이익률표시"],
        "netIncome": ["netIncome", "net_income", "profit", "순이익", "당기순이익", "순이익표시"],
        "debtRatio": ["debtRatio", "debt_ratio", "debtToEquity", "부채비율", "부채비율표시"],
        "fundamentalScore": ["fundamentalScore", "fundamental_score", "score", "종합점수", "펀더멘털점수"],
    }.items():
        if not item.get(target):
            item[target] = _field_value(row, keys)
    for target, max_abs in {"per": 1000, "pbr": 1000, "roe": 1000, "debtRatio": 10000}.items():
        value = item.get(target)
        if value is not None and abs(float(value)) > max_abs:
            item[target] = None
    for target, keys in {
        "per": ["PER", "per", "pe", "trailingPE", "forwardPE", "주가수익비율", "PER표시"],
        "pbr": ["PBR", "pbr", "pb", "priceToBook", "주가순자산비율", "PBR표시"],
    }.items():
        if not item.get(target):
            item[target] = _field_value(row, keys)
    return item


def _blank_company_item(symbol: str, name: str, market: str, reason: str) -> dict[str, Any]:
    return {
        "id": f"company-{market}-{symbol}",
        "symbol": symbol,
        "name": name,
        "market": market,
        "eps": None,
        "per": None,
        "pbr": None,
        "roe": None,
        "revenue": None,
        "operatingProfit": None,
        "netIncome": None,
        "debtRatio": None,
        "fundamentalScore": None,
        "flowScore": None,
        "source": "",
        "sourceFiles": [],
        "matchedRows": 0,
        "_missingReason": reason,
    }


def _has_financial_value(item: dict[str, Any]) -> bool:
    return any(
        bool(item.get(key))
        for key in ("eps", "per", "pbr", "roe", "revenue", "operatingProfit", "netIncome", "debtRatio")
    )


def _company_finalize(item: dict[str, Any], has_sources: bool) -> dict[str, Any]:
    item = dict(item)
    item["missingFields"] = _missing_fields(item)
    matched_rows = int(item.get("matchedRows") or 0)
    has_values = _has_financial_value(item)

    if not has_sources:
        item["missingReason"] = "기업분석 재무 원본 CSV/API가 없습니다."
        item["dataStatus"] = "NO_DATA"
        item["connectionStatus"] = "재무 원본 없음"
    elif matched_rows <= 0:
        # ETF·채권·소형주 등 재무 CSV 미수록 → 사용자에게 "재무 원본 없음"으로 표시
        item["missingReason"] = item.get("_missingReason") or "재무 원본 없음 (ETF·채권·소형주 등은 재무 데이터가 수집되지 않을 수 있습니다.)"
        item["dataStatus"] = "NO_DATA"
        item["connectionStatus"] = "재무 원본 없음"
    elif item.get("hasDartData") and has_values:
        item["missingReason"] = "DART 재무 원본은 연결됐지만 EPS/PER/PBR 등 일부 항목은 원천 값이 부족합니다."
        item["dataStatus"] = "PARTIAL"
        item["connectionStatus"] = "DART 연결 · 일부 항목 부족"
    elif item["missingFields"] or not has_values:
        item["missingReason"] = "재무 원본 행은 연결됐지만 일부 항목 값이 비어 있습니다."
        item["dataStatus"] = "PARTIAL"
        item["connectionStatus"] = "값 비어 있음"
    else:
        item["missingReason"] = ""
        item["dataStatus"] = "NORMAL"
        item["connectionStatus"] = "정상"
    item.pop("_missingReason", None)
    return item


def _company_target_items(market: str, names: dict[str, str]) -> dict[str, dict[str, Any]]:
    targets: dict[str, dict[str, Any]] = {}
    for row in _all_symbol_rows():
        item_market = _infer_market(_symbol(row), _text(row, ["market", "시장", "_market"], market))
        if market != "all" and item_market != market:
            continue
        symbol = _symbol(row, item_market)
        if not symbol:
            continue
        name = _display_name(row, symbol, item_market, names)
        key = f"{item_market}-{symbol}"
        targets.setdefault(key, {"symbol": symbol, "name": name, "market": item_market})
    return targets


def _write_financial_gap_report(items: list[dict[str, Any]]) -> None:
    gaps = [item for item in items if item.get("connectionStatus") != "정상"]
    if not gaps:
        return
    path = _repo_root() / "reports" / "financial_data_gap_report.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "market",
        "symbol",
        "name",
        "connectionStatus",
        "dataStatus",
        "missingFields",
        "missingReason",
        "source",
        "updated_at",
    ]
    now = datetime.now().isoformat(timespec="seconds")
    try:
        with path.open("w", encoding="utf-8-sig", newline="") as fp:
            writer = csv.DictWriter(fp, fieldnames=fields)
            writer.writeheader()
            for item in gaps:
                writer.writerow({
                    "market": item.get("market", ""),
                    "symbol": item.get("symbol", ""),
                    "name": item.get("name", ""),
                    "connectionStatus": item.get("connectionStatus", ""),
                    "dataStatus": item.get("dataStatus", ""),
                    "missingFields": ", ".join(item.get("missingFields") or []),
                    "missingReason": item.get("missingReason", ""),
                    "source": item.get("source", ""),
                    "updated_at": now,
                })
    except Exception:
        return


@lru_cache(maxsize=32)
def _load_dart_map(market: str) -> dict[str, dict[str, Any]]:
    """reports/dart_financial_data_kr.csv → {symbol: row}"""
    dart: dict[str, dict[str, Any]] = {}
    if market not in ("kr", "all"):
        return dart
    path = _repo_root() / "reports" / "dart_financial_data_kr.csv"
    if not path.exists():
        return dart

    value_keys = (
        "revenue", "operating_income", "net_income", "total_equity", "total_debt",
        "total_assets", "current_assets", "current_liabilities", "eps", "per",
        "pbr", "roe", "debt_ratio", "operating_margin", "net_margin",
        "revenue_growth", "eps_growth", "quality_score", "value_score", "growth_score",
    )

    def _rank(row: dict[str, Any]) -> tuple[int, int]:
        filled = 0
        for key in value_keys:
            value = row.get(key)
            if value is not None and str(value).strip() not in ("", "None", "nan", "-", "0"):
                filled += 1
        try:
            year_num = int(float(str(row.get("year", "") or "0")[:4]))
        except Exception:
            year_num = 0
        return filled, year_num

    for row in _read_csv(path, 10000):
        sym = str(row.get("symbol", "")).strip()
        if not sym:
            continue
        existing = dart.get(sym)
        if existing is None or _rank(dict(row)) > _rank(existing):
            dart[sym] = dict(row)
            dart[sym.lstrip("0")] = dict(row)
    return dart


def _company_payload(market: str, limit: int, q: str) -> dict[str, Any]:
    market = _market_norm(market)
    names = _build_name_map()
    name_to_symbol = _name_to_symbol_map(names)
    query = str(q or "").strip().lower()
    paths = _company_paths(market)
    has_sources = bool(paths)

    merged: dict[str, dict[str, Any]] = {}
    targets = _company_target_items(market, names)

    for path in paths:
        for row in _read_csv_tables(path, 50000):
            item_market = _infer_market(_symbol(row), _text(row, ["market", "시장", "_market"], market))
            if market != "all" and item_market != market:
                continue

            sym = _company_symbol(row, item_market, name_to_symbol)
            if not sym:
                continue

            name = _display_name(row, sym, item_market, names)
            key = f"{item_market}-{sym}"
            row_item = _company_row_item(row, sym, name, item_market, path)

            if key in merged:
                merged[key] = _merge_company_item(merged[key], row_item)
            else:
                merged[key] = row_item
            targets.setdefault(key, {"symbol": sym, "name": name, "market": item_market})

    for key, target in targets.items():
        if key not in merged:
            merged[key] = _blank_company_item(
                target["symbol"],
                target["name"],
                target["market"],
                "보유/추천/관심 종목에는 포함됐지만 재무 CSV에서 매칭되는 행을 찾지 못했습니다.",
            )

    # ── DART 재무 데이터 오버레이 (가장 신뢰도 높음)
    dart_map = _load_dart_map(market)
    for item in merged.values():
        sym = item.get("symbol", "")
        dart_row = dart_map.get(sym) or dart_map.get(sym.lstrip("0")) or {}
        if dart_row:
            for dart_k, item_k in [
                ("roe", "roe"), ("debt_ratio", "debtRatio"),
                ("revenue", "revenue"), ("operating_income", "operatingProfit"),
                ("net_income", "netIncome"),
                ("operating_margin", "operatingMargin"), ("net_margin", "netMargin"),
                ("revenue_growth", "revenueGrowth"), ("eps_growth", "epsGrowth"),
                ("peg", "peg"), ("per", "per"), ("pbr", "pbr"),
                ("quality_score", "qualityScore"), ("growth_score", "growthScore"),
            ]:
                v = dart_row.get(dart_k)
                if v is not None and str(v).strip() not in ("", "None", "nan", "-"):
                    try:
                        item[item_k] = float(str(v).replace(",", ""))
                    except Exception:
                        item[item_k] = v
            item["hasDartData"] = True
            item["dartYear"] = str(dart_row.get("year", ""))
            # 매칭된 것으로 처리 (PARTIAL→DART_OK)
            if int(item.get("matchedRows") or 0) <= 0:
                item["matchedRows"] = 1

    items = [_company_finalize(item, has_sources) for item in merged.values()]
    if query:
        items = [
            item for item in items
            if query in item.get("symbol", "").lower() or query in item.get("name", "").lower()
        ]
    status_order = {"NORMAL": 0, "PARTIAL": 1, "NO_DATA": 2, "ERROR": 3}
    items.sort(key=lambda item: (status_order.get(item.get("dataStatus"), 9), item["market"], item["name"], item["symbol"]))
    max_limit = max(1, min(limit, 10000))
    items = items[:max_limit]

    normal_count = sum(1 for item in items if item.get("dataStatus") == "NORMAL")
    partial_count = sum(1 for item in items if item.get("dataStatus") == "PARTIAL")
    no_data_count = sum(1 for item in items if item.get("dataStatus") == "NO_DATA")

    return {
        "status": "OK" if items else "NO_DATA",
        "market": market,
        "count": len(items),
        "normalCount": normal_count,
        "partialCount": partial_count,
        "noDataCount": no_data_count,
        "items": items,
        "sourceFiles": [p.name for p in paths[:20]],
        "message": "company financial rows merged from company/clean/cards/kpi/valuation sources by market+symbol and name mapping",
    }

def _quote_files(market: str) -> list[Path]:
    return _direct_files(
        f"kis_current_price_{market}.csv",
        f"intraday_quote_snapshot_{market}.csv",
        f"data/kis_current_price_{market}.csv",
        f"data/intraday_quote_snapshot_{market}.csv",
        f"reports/kis_current_price_{market}.csv",
        f"reports/intraday_quote_snapshot_{market}.csv",
    )


def _recommendation_paths(market: str, mode: str, horizon: str) -> list[tuple[Path, str]]:
    exact = _direct_files(
        f"reports/mone_v36_final_recommendations_{market}_{mode}_{horizon}.csv",
        f"mone_v36_final_recommendations_{market}_{mode}_{horizon}.csv",
    )
    if exact:
        return [(path, "MATCH") for path in exact]

    fallback = _direct_files(
        f"reports/mone_v36_final_recommendations_{market}_balanced_{horizon}.csv",
        f"reports/mone_v36_final_recommendations_{market}_{mode}_swing.csv",
        f"reports/predictions.csv",
        f"predictions.csv",
        f"reports/v93_action_cards_{market}.csv",
        f"v93_action_cards_{market}.csv",
        f"candidate_universe_{market}.csv",
        f"data/candidate_universe_{market}.csv",
    )
    return [(path, "FALLBACK") for path in fallback]


def _recommendation_item(
    row: dict[str, Any],
    market: str,
    mode: str,
    horizon: str,
    source_status: str,
    source_mode: str,
    source_horizon: str,
    names: dict[str, str],
    quotes: dict[str, dict[str, Any]],
    watch: set[str],
) -> dict[str, Any] | None:
    sym = _symbol(row, market)
    if not sym:
        return None
    if market == "kr" and not re.fullmatch(r"\d{6}", sym):
        return None
    if market == "us" and not re.fullmatch(r"[A-Z.\-]{1,12}", sym):
        return None

    quote = quotes.get(sym, {})
    current = _num(_text(quote, PRICE_KEYS, "")) or _num(_text(row, PRICE_KEYS, ""))
    entry = _num(_text(row, ["entry", "entry_price", "entryPrice", "preferred_entry", "technical_entry", "support1", "진입가"], ""))
    if entry <= 0:
        entry = current

    # ── 기간별 정량 기준으로 손절/목표가 산출
    # short:  손절 -3~-5%, 목표 +4~+8%
    # swing:  손절 -5~-8%, 목표 +8~+18%
    # mid:    손절 -7~-12%, 목표 +15~+30%
    _horizon_bands = {
        "short": {"stop_mid": 0.961, "target_mid": 1.060},   # -3.9% / +6.0%
        "swing": {"stop_mid": 0.935, "target_mid": 1.130},   # -6.5% / +13.0%
        "mid":   {"stop_mid": 0.905, "target_mid": 1.220},   # -9.5% / +22.0%
    }
    _mode_risk = {"conservative": 0.85, "balanced": 1.0, "aggressive": 1.20}
    _mode_reward = {"conservative": 0.80, "balanced": 1.0, "aggressive": 1.30}

    band = _horizon_bands.get(horizon, _horizon_bands["swing"])
    risk_factor = _mode_risk.get(mode, 1.0)
    reward_factor = _mode_reward.get(mode, 1.0)

    stop = _num(_text(row, ["stop", "stop_loss", "stopLoss", "손절가"], ""))
    if stop <= 0 and entry > 0:
        raw_stop_pct = 1.0 - band["stop_mid"]
        stop = entry * (1.0 - raw_stop_pct * risk_factor)

    target = _num(_text(row, ["target", "target_price", "targetPrice", "take_profit1", "resistance1", "목표가"], ""))
    if target <= 0 and entry > 0:
        raw_target_pct = band["target_mid"] - 1.0
        target = entry * (1.0 + raw_target_pct * reward_factor)

    expected = _num(_text(row, ["expectedPrice", "expected_price", "예상가"], "")) or target

    probability = _text(row, ["probability", "win_probability", "probSwing", "prob_3d", "prob_5d", "확률"], "58")
    price_status = "NORMAL" if current > 0 else "PARTIAL"
    fallback_reason = ""
    if source_status == "FALLBACK":
        fallback_reason = "요청한 투자 성향/기간과 정확히 일치하는 추천 파일이 없어 대체 소스를 사용했습니다."
    if current <= 0:
        fallback_reason = (fallback_reason + " " if fallback_reason else "") + "현재가 매핑 필요."

    return {
        "id": f"{market.upper()}-{sym}",
        "symbol": sym,
        "name": _display_name(row, sym, market, names),
        "market": market,
        "mode": mode,
        "modeLabel": MODE_LABEL[mode],
        "horizon": horizon,
        "horizonLabel": HORIZON_LABEL[horizon],
        "sourceMode": source_mode or mode,
        "sourceHorizon": source_horizon or horizon,
        "sourceStatus": source_status,
        "fallbackReason": fallback_reason,
        "currentPrice": current if current > 0 else None,
        "currentPriceText": _price_text(current, market),
        "entry": entry if entry > 0 else None,
        "entryText": _optional_price_text(entry, market),
        "stop": stop if stop > 0 else None,
        "stopText": _optional_price_text(stop, market),
        "target": target if target > 0 else None,
        "targetText": _optional_price_text(target, market),
        "expectedPrice": expected if expected > 0 else None,
        "expectedPriceText": _optional_price_text(expected, market),
        "probability": _num(probability, 0),
        "probabilityText": _pct_text(probability),
        "prob1d": _pct_text(_text(row, ["prob1d", "prob_1d"], probability)),
        "prob3d": _pct_text(_text(row, ["prob3d", "prob_3d"], probability)),
        "prob5d": _pct_text(_text(row, ["prob5d", "prob_5d"], probability)),
        "priceDataStatus": price_status,
        "dataStatus": price_status,
        "warning_reason": "가격 일부 누락" if price_status == "PARTIAL" else "",
        "priceSource": _text(quote, ["_source_file"], "") or _text(row, ["_source_file", "sourceFile", "source"], ""),
        "source": _text(row, ["_source_file", "sourceFile", "source"], ""),
        "isWatch": sym in watch,
    }
def _recommendation_item(
    row: dict[str, Any],
    market: str,
    mode: str,
    horizon: str,
    source_status: str,
    source_mode: str,
    source_horizon: str,
    names: dict[str, str],
    quotes: dict[str, dict[str, Any]],
    watch: set[str],
) -> dict[str, Any] | None:
    sym = _symbol(row, market)
    if not sym:
        return None
    if market == "kr" and not re.fullmatch(r"\d{6}", sym):
        return None
    if market == "us" and not re.fullmatch(r"[A-Z.\-]{1,12}", sym):
        return None

    quote = quotes.get(sym, {})
    computed_fields: list[str] = []
    profile = _strategy_profile(mode)
    sector = _text(row, ["sector", "sectorLabel"], "") or _sector_lookup(market).get(sym, "")
    risk_score_raw = _text(row, ["riskScore", "risk_score"], "")
    risk_score = _num(risk_score_raw) if risk_score_raw != "" else None
    risk_stability_raw = _text(row, ["riskStabilityScore", "risk_stability_score"], "")
    risk_stability_score = _num(risk_stability_raw) if risk_stability_raw != "" else (
        round(_clamp(100.0 - risk_score, 0.0, 100.0), 1) if risk_score is not None else None
    )
    expected_value_raw = _text(row, ["expectedValue", "expected_value", "ev"], "")
    expected_value = _num(expected_value_raw) if expected_value_raw != "" else None

    current = _num(_text(quote, PRICE_KEYS, "")) or _num(_text(row, PRICE_KEYS, ""))
    entry = _num(_text(row, ["entry", "entry_price", "entryPrice", "preferred_entry", "technical_entry", "support1"], ""))
    if entry <= 0:
        entry = current
        if entry > 0:
            _computed_append(computed_fields, "entry_from_current_price")
    if current <= 0 and entry > 0:
        current = entry
        _computed_append(computed_fields, "current_price_from_entry")

    stop = _num(_text(row, ["stop", "stop_loss", "stopLoss", "stopPrice"], ""))
    if stop <= 0 and entry > 0:
        stop = entry * profile["stop"]
        _computed_append(computed_fields, "stop_from_strategy")

    target = _num(_text(row, ["target", "target_price", "targetPrice", "take_profit1", "resistance1"], ""))
    if target <= 0 and entry > 0:
        target = entry * profile["target"]
        _computed_append(computed_fields, "target_from_strategy")

    # Strategy x horizon display values must not collapse into the same
    # entry/stop/target set. Some source CSV files have identical raw prices
    # across conservative/balanced/aggressive and short/swing/mid. Keep the
    # same candidate universe, but create transparent strategy-adjusted risk
    # levels from current/entry gap and original risk-reward width.
    # This is marked in computedFields so the UI can explain that values are
    # adjusted for strategy/period comparison rather than raw source prices.
    source_mismatch = bool(source_status == "FALLBACK" and ((source_mode and source_mode != mode) or (source_horizon and source_horizon != horizon)))
    if entry > 0:
        raw_entry = entry
        raw_stop = stop
        raw_target = target
        horizon_factor = {"short": 0.68, "swing": 1.0, "mid": 1.32}.get(horizon, 1.0)
        mode_gap_factor = {"conservative": 0.78, "balanced": 1.0, "aggressive": 1.18}.get(mode, 1.0)
        mode_risk_factor = {"conservative": 0.72, "balanced": 1.0, "aggressive": 1.24}.get(mode, 1.0)
        mode_reward_factor = {"conservative": 0.78, "balanced": 1.0, "aggressive": 1.35}.get(mode, 1.0)

        if current > 0:
            raw_gap_pct = (raw_entry - current) / current
            # For already-below-entry candidates, keep direction but scale width.
            entry = current * (1.0 + raw_gap_pct * mode_gap_factor * horizon_factor)

        if entry > 0:
            raw_risk_pct = abs((raw_entry - raw_stop) / raw_entry) if raw_stop > 0 and raw_entry > 0 else abs(1.0 - profile["stop"])
            raw_reward_pct = abs((raw_target - raw_entry) / raw_entry) if raw_target > 0 and raw_entry > 0 else abs(profile["target"] - 1.0)
            risk_pct = max(0.012, min(0.18, raw_risk_pct * mode_risk_factor * horizon_factor))
            reward_pct = max(0.025, min(0.35, raw_reward_pct * mode_reward_factor * horizon_factor))
            stop = entry * (1.0 - risk_pct)
            target = entry * (1.0 + reward_pct)
            expected = target

        if source_mismatch:
            _computed_append(computed_fields, "strategy_horizon_overlay_from_fallback")
        else:
            _computed_append(computed_fields, "strategy_horizon_adjusted_from_source")

    expected = _num(_text(row, ["expectedPrice", "expected_price"], ""))
    if expected <= 0:
        expected = target if target > 0 else current * (1 + max(profile["target"] - 1, 0.03))
        if expected > 0:
            _computed_append(computed_fields, "expected_price_from_target")

    probability_raw = _text(row, ["probability", "win_probability", "probSwing", "prob_3d", "prob_5d"], "")
    raw_probability = _prob_number(probability_raw, 0.0)
    # Do not turn an absent or weak observed rate into a favourable 45–70%
    # pseudo-probability.  The former fallback made loss-making candidates look
    # investable.  Preserve an input probability verbatim and label its source;
    # absent evidence is explicitly unavailable.
    probability: float | None = round(_clamp(raw_probability), 1) if probability_raw else None
    probability_source = "SOURCE_UNVERIFIED" if probability is not None else "UNAVAILABLE_NOT_MEASURED"
    if probability is None:
        _computed_append(computed_fields, "probability_not_measured")
    prob1d = round(_clamp(probability - 1.0), 1) if probability is not None else None
    prob3d = round(_clamp(probability + (0.5 if horizon == "short" else 1.0)), 1) if probability is not None else None
    prob5d = round(_clamp(probability + (1.5 if horizon == "swing" else 0.5)), 1) if probability is not None else None
    prob10d = round(_clamp(probability + (2.0 if horizon == "mid" else 1.0)), 1) if probability is not None else None

    # 실제 데이터 품질 기준: KIS 실시간 현재가 있으면 NORMAL, 없으면 PARTIAL
    has_live_quote = bool(_text(quote, PRICE_KEYS, ""))
    price_status = "NORMAL" if has_live_quote else ("PARTIAL" if current > 0 else "PRICE_PENDING")
    fallback_reason = ""
    if source_status == "FALLBACK":
        fallback_reason = "요청한 투자 성향/기간과 정확히 일치하는 추천 파일이 없어 대체 소스를 사용했습니다."
    if "current_price_from_entry" in computed_fields:
        fallback_reason = (fallback_reason + " " if fallback_reason else "") + "현재가는 진입가 기준으로 보강했습니다."

    # ── 이벤트/적응형 보정치 (표시 전용 — decisionBucket/finalScore에는 반영 안 함) ──
    try:
        from app.services import event_context as _ec

        evt_ctx = _ec.get_event_context(sym, market)
        event_score_adjustment = round(_ec.compute_event_score_adjustment(evt_ctx), 2)
        event_tags = {
            "newsEventTag": evt_ctx.get("newsEventTag", "unknown"),
            "disclosureEventTag": evt_ctx.get("disclosureEventTag", "unknown"),
            "earningsEventTag": evt_ctx.get("earningsEventTag", "unknown"),
            "macroEventTag": evt_ctx.get("macroEventTag", "unknown"),
            "sectorEventTag": evt_ctx.get("sectorEventTag", "unknown"),
        }
    except Exception:
        event_score_adjustment = None
        event_tags = {}

    try:
        from app.services import adaptive_weights as _aw

        adaptive_row = _aw.apply_adaptive_adjustment({**row, **event_tags, "market": market, "mode": mode, "horizon": horizon})
        adaptive_score_adjustment = adaptive_row.get("adaptiveScoreAdjustment", 0.0)
        adaptive_learning_status = adaptive_row.get("adaptiveLearningStatus", "LOW_SAMPLE")
    except Exception:
        adaptive_score_adjustment = None
        adaptive_learning_status = "DISABLED"

    # ── event + adaptive 보정치를 finalScore에 반영 ──
    _total_score_adj = (event_score_adjustment or 0.0) + (adaptive_score_adjustment or 0.0)
    _base_fs = _num(_text(row, ["finalScore", "final_score", "finalRankScore"], "")) or None
    _adjusted_fs = (
        round(_clamp(_base_fs + _total_score_adj, 0.0, 100.0), 1)
        if _base_fs is not None and _total_score_adj != 0.0
        else _base_fs
    )
    _decision_bucket = _text(row, ["decisionBucket", "decision_bucket"], "")
    if _total_score_adj <= -5.0 and _decision_bucket == "오늘 진입":
        _decision_bucket = "관찰"

    return {
        "id": f"{market.upper()}-{sym}",
        "symbol": sym,
        "name": _display_name(row, sym, market, names),
        "market": market,
        "mode": mode,
        "modeLabel": MODE_LABEL[mode],
        "horizon": horizon,
        "horizonLabel": HORIZON_LABEL[horizon],
        "sourceMode": source_mode or mode,
        "sourceHorizon": source_horizon or horizon,
        "sourceStatus": source_status,
        "fallbackReason": fallback_reason,
        "currentPrice": current if current > 0 else None,
        "currentPriceText": _price_text(current, market),
        "entry": entry if entry > 0 else None,
        "entryText": _optional_price_text(entry, market),
        "stop": stop if stop > 0 else None,
        "stopText": _optional_price_text(stop, market),
        "target": target if target > 0 else None,
        "targetText": _optional_price_text(target, market),
        "expectedPrice": expected if expected > 0 else None,
        "expectedPriceText": _optional_price_text(expected, market),
        "probability": probability,
        "probabilityText": _pct_text(probability) if probability is not None else "실측 확률 미산출",
        "probabilitySource": probability_source,
        "prob1d": _pct_text(_text(row, ["prob1d", "prob_1d"], prob1d)),
        "prob3d": _pct_text(_text(row, ["prob3d", "prob_3d"], prob3d)),
        "prob5d": _pct_text(_text(row, ["prob5d", "prob_5d"], prob5d)),
        "prob10d": _pct_text(_text(row, ["prob10d", "prob_10d"], prob10d)),
        "priceDataStatus": price_status,
        "dataStatus": price_status,
        "warning_reason": "자동 보강값 포함" if computed_fields else "",
        "priceSource": _text(quote, ["_source_file"], "") or _text(row, ["_source_file", "sourceFile", "source"], ""),
        "source": _text(row, ["_source_file", "sourceFile", "source"], ""),
        "generatedAt": _text(row, ["generatedAt", "recoGeneratedAt", "recommendationDate", "updatedAt", "createdAt"], ""),
        "recoGeneratedAt": _text(row, ["generatedAt", "recoGeneratedAt", "recommendationDate", "updatedAt", "createdAt"], ""),
        "computedFields": computed_fields,
        "isWatch": sym in watch,
        # ── CSV에서 직접 전달되는 새 필드 (generate_kr_recommendations 출력)
        "sector": sector,
        "peg": _num(_text(row, ["peg"], "")) or None,
        "debtRatio": _num(_text(row, ["debtRatio", "debt_ratio"], "")) or None,
        "operatingMargin": _num(_text(row, ["operatingMargin", "operating_margin"], "")) or None,
        "revenueGrowth": _num(_text(row, ["revenueGrowth", "revenue_growth"], "")) or None,
        "epsGrowth": _num(_text(row, ["epsGrowth", "eps_growth"], "")) or None,
        "finQualityScore": _num(_text(row, ["finQualityScore", "fin_quality_score"], "")) or None,
        "decisionBucket": _decision_bucket,
        "timingLabel": _text(row, ["timingLabel", "timing_label"], ""),
        "timingReason": _text(row, ["timingReason", "timing_reason"], ""),
        "expectedEntryPrice": _text(row, ["expectedEntryPrice", "expected_entry_price"], ""),
        "surgeLabel": _text(row, ["surgeLabel", "surge_label"], ""),
        "evNegative": _text(row, ["evNegative", "ev_negative"], ""),
        "maConvergence": _text(row, ["maConvergence", "ma_convergence"], ""),
        "supplySignal": _text(row, ["supplySignal", "supply_signal"], ""),
        "instBuy5d": _text(row, ["instBuy5d", "inst_buy_5d"], ""),
        "foreignBuy5d": _text(row, ["foreignBuy5d", "foreign_buy_5d"], ""),
        "isUndervaluedGrowth": _text(row, ["isUndervaluedGrowth", "is_undervalued_growth"], ""),
        "finReason": _text(row, ["finReason", "fin_reason"], ""),
        "roe": _text(row, ["roe", "ROE"], ""),
        "newsRiskPenalty": _num(_text(row, ["newsRiskPenalty", "news_risk_penalty", "eventRiskScore"], "")) or 0,
        "marketRegime": _text(row, ["marketRegime", "market_regime"], ""),
        # ── 세부 점수 (quant_overlay 전 CSV 원본; overlay가 덮어씀)
        "finalScore": _adjusted_fs,
        "finalRankScore": _adjusted_fs,
        "baseScore": _num(_text(row, ["baseScore", "base_score"], "")) or None,
        "upsideScore": _num(_text(row, ["upsideScore", "upside_score"], "")) or None,
        "riskScore": risk_score,
        "riskStabilityScore": risk_stability_score,
        "momentumScore": _num(_text(row, ["momentumScore", "momentum_score"], "")) or None,
        "entryScore": _num(_text(row, ["entryScore", "entry_score"], "")) or None,
        "rrScore": _num(_text(row, ["rrScore", "rr_score"], "")) or None,
        "qualityScore": _num(_text(row, ["qualityScore", "quality_score"], "")) or None,
        "expectedValue": expected_value,
        "expectedValueText": f"{expected_value:+.1f}%" if expected_value is not None else "",
        "eventScoreAdjustment": event_score_adjustment,
        "adaptiveScoreAdjustment": adaptive_score_adjustment,
        "adaptiveLearningStatus": adaptive_learning_status,
        **event_tags,
    }


@lru_cache(maxsize=2048)
def _ohlcv_row_count(market: str, symbol: str) -> int:
    market = _market_norm(market)
    sym = _symbol({"symbol": symbol}, market)
    path = _repo_root() / "data" / "market" / "ohlcv" / f"{market}_{sym}_daily.csv"
    count = 0
    for row in _read_csv(path, 1000):
        close = _num(_text(row, ["close", "Close", "stck_clpr", "종가"], ""))
        if close > 0:
            count += 1
    return count


@lru_cache(maxsize=2048)
def _ohlcv_latest_date(market: str, symbol: str) -> str:
    market = _market_norm(market)
    sym = _symbol({"symbol": symbol}, market)
    path = _repo_root() / "data" / "market" / "ohlcv" / f"{market}_{sym}_daily.csv"
    latest = ""
    for row in _read_csv(path, 5000):
        value = str(row.get("date") or row.get("Date") or "").strip()
        if value:
            latest = value
    if re.fullmatch(r"\d{8}", latest):
        return f"{latest[:4]}-{latest[4:6]}-{latest[6:8]}"
    if re.match(r"\d{4}-\d{2}-\d{2}", latest):
        return latest[:10]
    return latest[:10] if latest else ""


def _clear_stale_ohlcv_short_warning(item: dict[str, Any]) -> dict[str, Any]:
    market = _market_norm(str(item.get("market") or "kr"))
    symbol = str(item.get("symbol") or "")
    count = _ohlcv_row_count(market, symbol)
    latest_date = _ohlcv_latest_date(market, symbol)
    item["ohlcvCount"] = max(int(item.get("ohlcvCount") or 0), count)
    if latest_date:
        item["ohlcvLatestDate"] = latest_date
        item["latestDataDate"] = latest_date
        item["dataDate"] = latest_date
        item["dataBasisLabel"] = "미장 장마감 기준" if market == "us" else "국장 장마감 기준"
    if count < 30:
        return item

    def is_ohlcv_short(value: Any) -> bool:
        text = str(value or "").lower()
        return "ohlcv" in text and ("30" in text or "거래일" in text or "미만" in text or "short" in text)

    if is_ohlcv_short(item.get("quantReason")):
        item["quantReason"] = ""
    if str(item.get("quantDataStatus") or "").upper() == "DATA_PENDING":
        item["quantDataStatus"] = "PARTIAL"
    if str(item.get("dataStatus") or "").upper() == "DATA_PENDING":
        item["dataStatus"] = "PARTIAL" if item.get("currentPrice") else "PRICE_PENDING"

    for key in ("cautionReasons", "infoReasons"):
        values = item.get(key)
        if isinstance(values, list):
            item[key] = [value for value in values if not is_ohlcv_short(value)]

    if item.get("tradeBlockStatus") == "CAUTION" and not item.get("cautionReasons"):
        item["tradeBlockStatus"] = "OK"

    tags = item.get("strategyTags")
    if isinstance(tags, list) and item.get("tradeBlockStatus") == "OK":
        item["strategyTags"] = [tag for tag in tags if str(tag).upper() != "CAUTION"]

    fields = item.setdefault("computedFields", [])
    if isinstance(fields, list) and "ohlcv_status_refreshed_from_file" not in fields:
        fields.append("ohlcv_status_refreshed_from_file")
    return item


def _light_correction_summary(market: str, mode: str, horizon: str) -> dict[str, Any]:
    path = _repo_root() / "reports" / "virtual_validation_results.csv"
    rows = _read_csv(path, 100000)
    filtered = [
        row for row in rows
        if str(row.get("market") or "").lower() == market
        and str(row.get("mode") or "").lower() == mode
        and str(row.get("horizon") or "").lower() == horizon
    ]
    filtered.sort(key=lambda row: str(row.get("validationDueDate") or row.get("createdAt") or row.get("date") or ""), reverse=True)
    evaluated = [
        row for row in filtered
        if str(row.get("result") or "").upper() not in {"", "PENDING", "VALIDATABLE", "DATA_PENDING"}
    ]
    executed = [
        row for row in evaluated
        if str(row.get("isExecuted") or row.get("executed") or "").lower() in {"true", "1", "yes", "executed", "체결"}
    ]
    failures: list[dict[str, Any]] = []
    for row in executed[:3]:
        text = " ".join(str(row.get(key) or "") for key in ("result", "reason", "failureReason", "dataStatus")).lower()
        return_pct = _num(row.get("returnPct"))
        if "stop" in text or "손절" in text or (return_pct < 0):
            failures.append(row)
        else:
            break
    recent_evaluated = evaluated[:5]
    not_executed = [
        row for row in recent_evaluated
        if str(row.get("result") or "").upper() in {"NOT_EXECUTED", "NO_TOUCH", "ENTRY_NOT_TOUCHED"}
        or str(row.get("isExecuted") or "").lower() in {"false", "0", "no"}
    ]
    miss_rate = round(len(not_executed) / len(recent_evaluated) * 100, 2) if recent_evaluated else 0.0
    stop_active = len(failures) >= 3
    miss_active = len(recent_evaluated) >= 5 and miss_rate >= 60
    active = stop_active or miss_active
    penalty = (15.0 if stop_active else 0.0) + (8.0 if miss_active else 0.0)
    reason_parts: list[str] = []
    if stop_active:
        reason_parts.append("최근 3회 연속 체결 손절로 승률 15% 감산")
    if miss_active:
        reason_parts.append(f"최근 검증 미체결률 {miss_rate:.1f}%로 진입 밴드 보정 필요")
    return {
        "status": "OK",
        "market": market,
        "mode": mode,
        "horizon": horizon,
        "active": active,
        "penaltyPct": penalty if active else 0.0,
        "priorityDowngrade": active,
        "consecutiveStopFailures": len(failures),
        "recentEvaluatedCount": len(recent_evaluated),
        "recentNotExecutedCount": len(not_executed),
        "recentNotExecutedRate": miss_rate,
        "entryBandAction": "PULL_ENTRY_CLOSER" if miss_active else "KEEP",
        "threshold": 3,
        "source": path.name if path.exists() else "virtual_validation_results_missing",
        "correctionReasons": reason_parts,
        "validationPolicy": "entry_touch_only: low<=entry<=high only, not executed is not a win, same-bar target/stop uses stop-first",
        "reason": "최근 3회 연속 손절 실패로 승률 15% 감산" if active else "자가 보정 비활성",
    }


def _attribution_score_multiplier(market: str, mode: str, horizon: str) -> float:
    """VTJ attribution + Kelly payoff ratio 기반 복합 배율.

    1. attribution_feedback.json: 모드×호라이즌 VTJ 승률 기반 배율 (0.5~1.5)
    2. kelly_position_sizes.json: 팩터 귀속분석 payoff ratio 기반 미세 보정 (±0.1)
    두 값을 곱해 최종 배율 반환 (0.5~1.5 클램프).
    """
    base = 1.0
    try:
        path = _repo_root() / "data" / "attribution_feedback.json"
        if path.exists():
            with path.open(encoding="utf-8") as f:
                atf = json.load(f)
            for entry in atf.get("adjustments", []):
                # Feedback is a review proposal, not a live model change. It
                # must be market-specific and explicitly approved before use.
                if entry.get("suggestedOnly", False) or entry.get("manualApprovalRequired", False):
                    continue
                if (
                    str(entry.get("market") or "").lower() == market.lower()
                    and
                    str(entry.get("mode") or "").lower() == mode.lower()
                    and str(entry.get("horizon") or "").lower() == horizon.lower()
                ):
                    base = float(entry.get("multiplier") or 1.0)
                    break
    except Exception:
        pass

    # Kelly payoff 보정: 실측 payoff > 이론 payoff → 최대 +0.1
    kelly_adj = 0.0
    try:
        kelly_path = _repo_root() / "reports" / "kelly_position_sizes.json"
        if kelly_path.exists():
            with kelly_path.open(encoding="utf-8") as f:
                kelly_data = json.load(f)
            key = f"{mode.lower()}_{horizon.lower()}"
            entry = kelly_data.get(key, {})
            if entry.get("dataSource") == "actual" and entry.get("payoffRatio", 0) > 0:
                # 이론 payoff ratio
                theoretical = {"short": 6.0 / 3.5, "swing": 13.0 / 6.5, "mid": 22.5 / 9.5}.get(
                    horizon.lower(), 1.7
                )
                actual_b = float(entry["payoffRatio"])
                # 실측이 이론보다 높으면 최대 +0.1, 낮으면 최대 -0.05
                if actual_b > theoretical:
                    kelly_adj = min(0.10, (actual_b - theoretical) / theoretical * 0.2)
                elif actual_b < theoretical * 0.7:
                    kelly_adj = max(-0.05, (actual_b - theoretical) / theoretical * 0.1)
    except Exception:
        pass

    return max(0.5, min(1.5, base + kelly_adj))


# ── 변동성 인지 재랭킹 ────────────────────────────────────────────────
# 2026-07-29 홀드아웃 검정(추천일 날짜순 60/40, 저널 642건):
#   같은 날 추천들의 평균을 빼 **공통 시장 요인을 제거**한 뒤에도
#     atr14_pct_at_entry   train ρ -0.427 / test ρ **-0.494**  (5분위 격차 -6.77%p)
#   즉 저변동 종목이 고변동 종목보다 시장조정 후 6.77%p 앞섰고, train/test에서
#   부호와 크기가 모두 유지됐다.
#
#   반면 앱이 실제로 순위를 매기던 점수는 반대였다:
#     final_rank_score     train ρ +0.026 / test ρ **-0.291**  (격차 -4.26%p)
#
# 그래서 finalScore를 버리지 않고 **변동성 항을 더해 보정**한다. 버리지 않는
# 이유는 표본이 KOSPI -24% **한 국면**뿐이기 때문이다 — 저변동 우위는 국면
# 의존적이라 상승장에서 뒤집힐 수 있다. 원점수는 `finalScoreRaw`로 남겨
# 두 랭킹을 계속 비교할 수 있게 한다.
#
# ⚠️ 이 보정은 기댓값을 (+)로 만든다고 보장하지 않는다. 홀드아웃에서 확인된
#    것은 "순위 매김이 덜 틀린다"까지다.
VOL_RERANK_WEIGHT = 0.35      # 원점수 0.65 + 변동성점수 0.35
VOL_ATR_REF_PCT = 3.0         # 이 값을 중앙으로 잡고 저변동에 가점


def _volatility_rank_score(item: dict[str, Any]) -> float | None:
    """ATR%가 낮을수록 높은 점수(0~100). 값이 없으면 None."""
    atr = _num(item.get("atr14Pct") or item.get("atr14_pct"))
    if not atr or atr <= 0:
        return None
    # ATR 1% -> 약 83점, 3% -> 50점, 6% -> 약 29점. 완만한 반비례.
    return _clamp(100.0 * VOL_ATR_REF_PCT / (VOL_ATR_REF_PCT + atr), 0, 100)


def _sync_final_rank_score(item: dict[str, Any]) -> dict[str, Any]:
    for key in ("finalScore", "quantScore", "finalRankScore"):
        score = _num(item.get(key))
        if score > 0:
            base = _clamp(score, 0, 100)
            item["finalScoreRaw"] = round(base, 1)
            vol = _volatility_rank_score(item)
            if vol is None:
                # 변동성을 모르면 원점수를 그대로 쓴다 — 없는 정보를 지어내지 않는다.
                item["volRerankApplied"] = False
                item["finalRankScore"] = round(base, 1)
            else:
                blended = base * (1 - VOL_RERANK_WEIGHT) + vol * VOL_RERANK_WEIGHT
                item["volRankScore"] = round(vol, 1)
                item["volRerankApplied"] = True
                item["finalRankScore"] = round(_clamp(blended, 0, 100), 1)
                item["finalScore"] = item["finalRankScore"]
            break
    return item


def _apply_light_correction(item: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    if not summary.get("active"):
        return item
    penalty = float(summary.get("penaltyPct") or 15.0)
    adjusted = dict(item)
    probability = _num(adjusted.get("probability"))
    if probability > 0:
        # 비율 감점이다. 예전엔 퍼센트포인트를 그대로 뺐는데(`- 15`), 그 값은
        # 낙관적인 백테스트 승률(44~55%) 스케일에 맞춰져 있었다. 승률 소스를
        # 라이브 실측(KR 10% 안팎)으로 바꾸자 10.5 - 15 = 음수 → 0.0으로 뭉개져
        # "승률 0%"가 떴다. 같은 함수가 점수는 이미 `* 0.85`로 비율 감점한다.
        adjusted["probability"] = round(
            max(0.0, probability * (1.0 - max(0.0, min(100.0, penalty)) / 100.0)), 1
        )
        adjusted["probabilityText"] = _pct_text(adjusted["probability"])
    for key in ("finalScore", "finalRankScore", "quantScore"):
        if isinstance(adjusted.get(key), (int, float)):
            adjusted[key] = round(float(adjusted[key]) * 0.85, 1)
    if summary.get("entryBandAction") == "PULL_ENTRY_CLOSER":
        current = _num(adjusted.get("currentPrice"))
        entry = _num(adjusted.get("entry"))
        stop = _num(adjusted.get("stop"))
        target = _num(adjusted.get("target"))
        if current > 0 and entry > 0 and abs(entry - current) / current > 0.03:
            risk_pct = abs(entry - stop) / entry if stop > 0 else 0.04
            reward_pct = abs(target - entry) / entry if target > 0 else max(risk_pct * 2, 0.06)
            risk_pct = min(max(risk_pct, 0.015), 0.12)
            reward_pct = min(max(reward_pct, risk_pct * 1.8), 0.25)
            new_entry = current * 0.98 if entry < current else current * 1.005
            item_market = str(adjusted.get("market") or "kr")
            adjusted["entry"] = round(new_entry, 2)
            adjusted["entryText"] = _optional_price_text(adjusted["entry"], item_market)
            adjusted["stop"] = round(new_entry * (1 - risk_pct), 2)
            adjusted["stopText"] = _optional_price_text(adjusted["stop"], item_market)
            adjusted["target"] = round(new_entry * (1 + reward_pct), 2)
            adjusted["targetText"] = _optional_price_text(adjusted["target"], item_market)
            adjusted.setdefault("computedFields", []).append("self_correction_entry_band_adjusted")
            adjusted["entryBandCorrection"] = "recent no-touch rate was high, entry band pulled closer to current price with original risk width preserved"
    adjusted["selfCorrectionPenaltyPct"] = penalty
    adjusted["priorityDowngraded"] = True
    adjusted["validationPolicy"] = summary.get("validationPolicy")
    adjusted["warning_reason"] = (
        f"{adjusted.get('warning_reason')} · {summary.get('reason')}"
        if adjusted.get("warning_reason")
        else str(summary.get("reason") or "자가 보정 감산 적용")
    )
    return _sync_final_rank_score(adjusted)


def _apply_chart_signal_overlay(item: dict[str, Any], mode: str, horizon: str) -> dict[str, Any]:
    adjusted = dict(item)
    market = _market_norm(str(adjusted.get("market") or "kr"))
    symbol = str(adjusted.get("symbol") or "").strip()
    if not symbol:
        return adjusted
    try:
        from app.services import final_engine

        overlay = final_engine._chart_signal_overlay(symbol, market, adjusted, _mode_norm(mode), _horizon_norm(horizon))  # type: ignore[attr-defined]
    except Exception as exc:
        overlay = {
            "chartSignalUsed": False,
            "lineSignalUsed": False,
            "supportResistanceUsed": False,
            "trendlineUsed": False,
            "supportUsed": False,
            "resistanceUsed": False,
            "volumeZoneUsed": False,
            "fakeBreakoutRiskUsed": False,
            "dataSourceType": "unavailable",
            "chartSignalBadges": ["fallback 데이터", "차트 표시만"],
            "chartSignalSummary": {
                "status": "error",
                "recommendedIntegration": "chart display only / recommendation not used",
                "displayOnly": ["ZigZag", "retracement", "fakeBreakout"],
                "usedSignals": [],
                "badges": ["fallback 데이터", "차트 표시만"],
                "notes": [f"chart overlay failed: {exc}"],
            },
            "entryBasis": "unavailable",
            "targetBasis": "unavailable",
            "stopBasis": "unavailable",
            "supportDistancePct": None,
            "resistanceDistancePct": None,
            "trendlineDistancePct": None,
            "riskRewardRatio": None,
            "chartScoreAdjustment": 0.0,
        }
    adjusted.update(overlay)
    score_adjustment = _num(overlay.get("chartScoreAdjustment"))
    if score_adjustment:
        for key in ("finalScore", "finalRankScore", "quantScore"):
            score = _num(adjusted.get(key))
            if score > 0:
                adjusted[key] = round(_clamp(score + score_adjustment, 0, 100), 1)
        fields = adjusted.setdefault("computedFields", [])
        if isinstance(fields, list) and "chart_signal_overlay" not in fields:
            fields.append("chart_signal_overlay")
    return _sync_final_rank_score(adjusted)


@lru_cache(maxsize=8)
def _scan_coverage(market: str) -> dict[str, Any]:
    repo = _repo_root()
    candidate_rows: list[dict[str, Any]] = []
    for path in _direct_files(
        f"candidate_universe_{market}.csv",
        f"data/candidate_universe_{market}.csv",
        f"reports/candidate_universe_{market}.csv",
    ):
        candidate_rows.extend(_read_csv(path, 100000))
    candidate_symbols = {_symbol(row, market) for row in candidate_rows if _symbol(row, market)}
    ohlcv_dir = repo / "data" / "market" / "ohlcv"
    ohlcv_symbols = {
        p.name[len(f"{market}_"):-len("_daily.csv")].upper()
        for p in ohlcv_dir.glob(f"{market}_*_daily.csv")
    } if ohlcv_dir.exists() else set()
    quote_rows = _read_csv(repo / "reports" / "price_collection_coverage_audit.csv", 100000)
    quote_market_rows = [row for row in quote_rows if str(row.get("market") or "").lower() == market]
    quote_ok = [
        row for row in quote_market_rows
        if str(row.get("status") or "").upper() == "NORMAL"
        or str(row.get("hasCurrentPrice") or "").lower() == "true"
        or str(row.get("currentPriceStatus") or "").upper() == "NORMAL"
    ]
    latest_quote_rows: list[dict[str, Any]] = []
    for path in _direct_files(
        f"reports/kis_current_price_{market}.csv",
        f"data/stockapp/kis_current_price_{market}.csv",
        f"kis_current_price_{market}.csv",
    ):
        rows = _read_csv(path, 100000)
        if rows:
            latest_quote_rows = rows
            break
    latest_quote_symbols = {
        _symbol(row, market)
        for row in latest_quote_rows
        if _symbol(row, market)
        and (
            str(row.get("ok") or "").lower() == "true"
            or _num(row.get("currentPrice")) is not None
            or _num(row.get("current_price")) is not None
            or _num(row.get("last_price")) is not None
        )
    }
    target_rows: list[dict[str, Any]] = []
    for path in _direct_files(
        f"data/stockapp/kis_collection_targets_{market}.csv",
        f"reports/kis_collection_targets_{market}.csv",
        f"kis_collection_targets_{market}.csv",
    ):
        rows = _read_csv(path, 100000)
        if rows:
            target_rows = rows
            break
    target_symbols = {
        _symbol(row, market)
        for row in target_rows
        if _symbol(row, market)
    }
    quote_coverage_count = max(len(quote_ok), len(latest_quote_symbols))
    quote_target_count = max(len(quote_market_rows), len(target_symbols))
    full_threshold = 1500 if market == "kr" else 3000
    universe_count = len(candidate_symbols | ohlcv_symbols)
    is_full_market = universe_count >= full_threshold
    return {
        "market": market,
        "universeScope": "FULL_MARKET_READY" if is_full_market else "CURATED_UNIVERSE",
        "candidateUniverseCount": len(candidate_symbols),
        "ohlcvSymbolCount": len(ohlcv_symbols),
        "localScanUniverseCount": universe_count,
        "fullMarketThreshold": full_threshold,
        "quoteCoverageCount": quote_coverage_count,
        "quoteTargetCount": quote_target_count,
        "quoteCoveragePct": round(quote_coverage_count / quote_target_count * 100, 2) if quote_target_count else 0.0,
        "isFullMarket": is_full_market,
        "message": (
            "Full market scan ready"
            if is_full_market
            else "Curated universe only: expand symbol master, OHLCV, quote, news/disclosure/fundamental collection before labeling this as full-market scan."
        ),
    }


def _scan_coverage_fast(market: str) -> dict[str, Any]:
    return {
        "market": _market_norm(market),
        "universeScope": "CURATED_UNIVERSE",
        "isFullMarket": False,
        "message": "Curated universe only. Detailed scan coverage is deferred to the data audit endpoints.",
    }


def _validation_policy_payload() -> dict[str, Any]:
    return {
        "executionRule": "A recommendation is executed only when actual low <= entry <= high during the validation window.",
        "successRule": "Only executed trades that hit target are counted as wins.",
        "lossRule": "Executed trades that hit stop are counted as losses.",
        "sameBarRule": "If target and stop both touch in the same daily bar, stop is assumed first.",
        "notExecutedRule": "Not-executed predictions are excluded from win-rate and return, but feed entry-band correction.",
        "dataRule": "Missing OHLCV remains DATA_PENDING and is never counted as success.",
    }


def _reco_file_version(market: str, mode: str, horizon: str) -> int:
    """추천 CSV의 정밀 수정 시각 반환.
    파일이 바뀌면 lru_cache 키가 달라져 자동 갱신된다."""
    try:
        path = _repo_root() / "reports" / f"mone_v36_final_recommendations_{market}_{mode}_{horizon}.csv"
        if path.exists():
            return path.stat().st_mtime_ns
    except Exception:
        pass
    return 0


@lru_cache(maxsize=256)
def _recommendations_payload_cached(market: str, mode: str, horizon: str, limit: int, watch_only: bool, _ver: int = 0) -> dict[str, Any]:
    market = _market_norm(market)
    mode = _mode_norm(mode)
    horizon = _horizon_norm(horizon)
    max_allowed = min(50, runtime_limits.recommendation_max_symbols())
    limit = runtime_limits.clamp_limit(limit, 20, max_allowed)

    if market == "all":
        merged: list[dict[str, Any]] = []
        source_files: list[str] = []
        for item_market in ("kr", "us"):
            _ver = _reco_file_version(item_market, _mode_norm(mode), _horizon_norm(horizon))
            payload = _recommendations_payload_cached(item_market, mode, horizon, limit, watch_only, _ver)
            merged.extend(payload.get("items", []))
            source_files.extend(payload.get("sourceFiles", []))
        deduped: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in merged:
            key = f"{item.get('market')}-{item.get('symbol')}"
            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
            if len(deduped) >= limit:
                break
        limit_meta = runtime_limits.limit_meta(
            total_count=len(merged),
            processed_count=len(deduped),
            limit=limit,
            max_allowed=max_allowed,
            dataSourceType="mixed",
        )
        return {
            "status": "OK" if deduped else "NO_DATA",
            "market": "all",
            "mode": mode,
            "horizon": horizon,
            "count": len(deduped),
            "uniqueCount": len(seen),
            "hiddenCount": 0,
            **limit_meta,
            "scanCoverage": {"kr": _scan_coverage_fast("kr"), "us": _scan_coverage_fast("us")},
            "validationPolicy": _validation_policy_payload(),
            "sourceFiles": source_files[:20],
            "items": deduped,
        }

    paths = _recommendation_paths(market, mode, horizon)
    if not any(_read_csv(path, 1) for path, _ in paths):
        return {"status": "NO_DATA", "market": market, "mode": mode, "horizon": horizon,
                "items": [], "count": 0, "sourceFiles": [path.name for path, _ in paths]}
    names = _build_recommendation_name_map(market, mode, horizon, _ver)
    quotes = _quote_index(market)
    watch = _watch_symbols()
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    source_files: list[str] = []
    correction_state: dict[str, Any] = _light_correction_summary(market, mode, horizon)
    attr_mult: float = _attribution_score_multiplier(market, mode, horizon)

    scanned_count = 0
    scan_limit = min(max(limit * 3, limit), max_allowed * 3)
    for path, source_status in paths:
        if path.name not in source_files:
            source_files.append(path.name)
        rows = _read_csv(path, scan_limit)
        scanned_count += len(rows)
        for row in rows:
            source_mode, source_horizon = _extract_source_mode_horizon(path, row)
            if source_status == "MATCH":
                source_mode = source_mode or mode
                source_horizon = source_horizon or horizon

            # Matrix/home comparisons should not become empty just because the
            # exact strategy x horizon source file is missing. In FALLBACK mode,
            # keep the nearest available source and mark sourceMode/sourceHorizon
            # on each item so the UI can show "동일 소스 확인" instead of hiding
            # the cell entirely. Exact MATCH rows are still preferred above.
            sym = _symbol(row, market)
            key = f"{market}-{sym}"
            if not sym or key in seen:
                continue
            if watch_only and sym not in watch:
                continue

            item = _recommendation_item(row, market, mode, horizon, source_status, source_mode, source_horizon, names, quotes, watch)
            if not item:
                continue
            published = source_status == "MATCH" and row.get("correctionInputContractVersion") == "correction-shadow-input-v1"
            if published:
                from app.services.recommendation_contract import preserve_published_inputs
                from app.engine.quant_scanner import indicators, load_ohlcv
                item = preserve_published_inputs(item, row)
                bars = load_ohlcv(_repo_root(), market, sym)
                item["indicators"] = indicators(bars) if bars else {}
                if bars:
                    item["ohlcvLatestDate"] = str(bars[-1].get("date") or "")[:10]
            else:
                try:
                    from app.engine.quant_scanner import apply_quant_overlay

                    item = apply_quant_overlay(item, _repo_root(), mode, horizon)
                except Exception:
                    item.setdefault("computedFields", []).append("quant_scanner_unavailable")
                item = _clear_stale_ohlcv_short_warning(item)
                if correction_state.get("active"):
                    item = _apply_light_correction(item, correction_state)
                    item.setdefault("computedFields", []).append("self_correction_penalty")
                if attr_mult != 1.0:
                    # probability는 이 코드베이스 전체에서 0~100 퍼센트다(0~1 분수가
                    # 아니다). 그런데 상한이 1.0으로 걸려 있어서, 배율이 적용되는
                    # 순간 8.9% 같은 값이 1.0으로 잘려 화면에 "승률 1%"로 떴다.
                    # 승률 소스가 낙관적인 백테스트(44~55%)였을 땐 어차피 상한에
                    # 걸려 늘 1.0이라 아무도 이상함을 못 느꼈다.
                    for _akey in ("finalRankScore", "probability"):
                        _val = item.get(_akey)
                        if _val is not None:
                            item[_akey] = round(_clamp(float(_val) * attr_mult, 0.0, 100.0), 1)
                    # 배율이 probability를 바꿨으면 표시 문자열도 같이 갱신한다.
                    # 안 그러면 숫자 필드(8.6)와 화면 문자열(8.9%)이 어긋난다.
                    if item.get("probability") is not None:
                        item["probabilityText"] = _pct_text(item["probability"])
                    item.setdefault("computedFields", []).append(f"attribution_mult_{attr_mult}")
                item = _apply_chart_signal_overlay(item, mode, horizon)
            try:
                from app.services.validation_display_policy import enrich_item_and_build
                enrich_item_and_build(item)
            except Exception:
                item.setdefault("validationDisplay", {})
                item.setdefault("journalEvidence", {})
            seen.add(key)
            items.append(item)
            if len(items) >= limit:
                break
        if len(items) >= limit:
            break

    # ── 마켓 레짐 로드 (EV/Score 필터 기준 조정에 사용)
    market_regime_pre: dict[str, Any] = {}
    try:
        from app.engine.quant_scanner import load_market_regime
        market_regime_pre = load_market_regime(_repo_root(), market)
    except Exception:
        pass
    _regime_key = market_regime_pre.get("regime", "SIDE")  # "BULL" | "BEAR" | "SIDE"

    # ── 레짐 어댑티브 매매 파라미터 로드
    try:
        from app.engine.walkforward_backtest import _REGIME_TRADE_PARAMS
        _trade_params = _REGIME_TRADE_PARAMS.get(_regime_key, _REGIME_TRADE_PARAMS["SIDE"])
    except Exception:
        _trade_params = {
            "atr_mult": (1.5, 3.2),
            "horizon_target": {"short": 1.038, "swing": 1.085, "mid": 1.22},
            "horizon_stop":   {"short": 0.965, "swing": 0.940, "mid": 0.882},
            "hold_days":      {"short": 3, "swing": 7, "mid": 22},
            "entry_window":   {"short": 2, "swing": 3, "mid": 4},
            "trail_pct":      None,
            "min_score":      50.0,
        }

    # ── EV 필터링
    # 매매비용이 EV에 이미 반영됨 (KR -0.295%, US -0.15%)
    # EV < 0: 비용 차감 후 기댓값 음수 → 전 전략 제외
    # 0 <= EV < 0.3: 보통 미만 → 보수형 제외, 균형/공격형 CAUTION
    # BEAR 장세: 기준 추가 강화 (EV < 0.3 → 보수형 제외)
    EV_HARD_CUTOFF = 0.0    # 비용 반영 후 EV 기준 (음수면 기댓값 손실)
    EV_SOFT_CUTOFF = 0.3    # 보통 등급 미만 (보수형 제외, 나머지 CAUTION)
    ev_negative_count = 0
    ev_hard_filtered_count = 0
    filtered_items: list[dict[str, Any]] = []
    for item in items:
        ev = item.get("expectedValue")
        ev_val = None
        try:
            ev_val = float(ev) if ev not in (None, "", "nan") else None
        except Exception:
            pass
        ev_negative = ev_val is not None and ev_val < 0
        item["evNegative"] = ev_negative
        if ev_negative:
            ev_negative_count += 1
        # EV < 0: 비용 반영 후 음수 → 전 전략 완전 제외
        if ev_val is not None and ev_val < EV_HARD_CUTOFF:
            ev_hard_filtered_count += 1
            continue
        # BEAR 장세에서 EV < 0.3: 보수형 완전 제외
        if _regime_key == "BEAR" and ev_val is not None and ev_val < EV_SOFT_CUTOFF:
            if mode == "conservative":
                ev_hard_filtered_count += 1
                continue
        # 0 <= EV < 0.3: 보수형 제외, 균형/공격형 CAUTION
        if ev_val is not None and ev_val < EV_SOFT_CUTOFF:
            if mode == "conservative":
                ev_hard_filtered_count += 1
                continue
            item["tradeBlockStatus"] = "EV_NEGATIVE"
            item["decisionBucket"] = "관찰"
            item.setdefault("strategyTags", [])
            if "CAUTION" not in item["strategyTags"]:
                item["strategyTags"].append("CAUTION")
        filtered_items.append(item)

    # ── finalScore 최소 임계치 필터 (전략 품질 보장)
    # BEAR 장세: 각 모드 기준 +5점 상향
    _score_floor: dict[str, float] = {
        "conservative": 48.0, "balanced": 45.0, "aggressive": 42.0,
    }
    if _regime_key == "BEAR":
        _score_floor = {k: v + 5.0 for k, v in _score_floor.items()}
    _min_score = _score_floor.get(mode, 45.0)
    score_filtered_items: list[dict[str, Any]] = []
    score_filtered_count = 0
    for item in filtered_items:
        fs = item.get("finalScore")
        try:
            fs_val = float(fs) if fs not in (None, "", "nan") else None
        except Exception:
            fs_val = None
        if fs_val is not None and fs_val < _min_score:
            score_filtered_count += 1
            continue
        score_filtered_items.append(item)
    filtered_items = score_filtered_items

    # ── 앙상블 보정 품질 게이트 (calibrationCount >= 10인 경우만 적용)
    # ensembleScore < 50: 충분한 실증 데이터가 있음에도 복합 점수 미달 → CAUTION
    # 보수형: 완전 제외 / 균형·공격형: 태그 추가 후 유지
    ensemble_filtered_count = 0
    ensemble_caution_items: list[dict[str, Any]] = []
    for item in filtered_items:
        e_score = item.get("ensembleScore")
        e_count = item.get("calibrationCount", 0)
        try:
            e_score_val = float(e_score) if e_score not in (None, "", "nan") else None
            e_count_val = int(e_count) if e_count not in (None, "", "nan") else 0
        except Exception:
            e_score_val = None
            e_count_val = 0
        if e_score_val is not None and e_count_val >= 10 and e_score_val < 50.0:
            if mode == "conservative":
                ensemble_filtered_count += 1
                continue
            item["tradeBlockStatus"] = "ENSEMBLE_LOW"
            item["decisionBucket"] = "관찰"
            item.setdefault("strategyTags", [])
            if "CAUTION" not in item["strategyTags"]:
                item["strategyTags"].append("CAUTION")
        ensemble_caution_items.append(item)
    filtered_items = ensemble_caution_items

    hidden_count = len(items) - len(filtered_items)

    market_regime = market_regime_pre  # 위에서 이미 로드

    limit_meta = runtime_limits.limit_meta(
        total_count=max(scanned_count, len(items)),
        processed_count=len(items),
        limit=limit,
        max_allowed=max_allowed,
        dataSourceType="mixed",
    )
    return {
        "status": "OK" if filtered_items else "NO_DATA",
        "market": market,
        "mode": mode,
        "horizon": horizon,
        "count": len(filtered_items),
        "uniqueCount": len(seen),
        "hiddenCount": hidden_count,
        **limit_meta,
        "evNegativeCount": ev_negative_count,
        "evHardFiltered": ev_hard_filtered_count,
        "evNegativeFiltered": ev_hard_filtered_count + (ev_negative_count - ev_hard_filtered_count if mode == "conservative" else 0),
        "scoreBelowFloor": score_filtered_count,
        "scoreFloor": _min_score,
        "ensembleLowFiltered": ensemble_filtered_count,
        "marketRegime": {
            **market_regime,
            "tradeParams": {
                "regime": _regime_key,
                "horizonTarget": _trade_params.get("horizon_target", {}),
                "horizonStop":   _trade_params.get("horizon_stop", {}),
                "holdDays":      _trade_params.get("hold_days", {}),
                "entryWindow":   _trade_params.get("entry_window", {}),
                "atrMult":       list(_trade_params.get("atr_mult", (1.5, 3.2))),
                "trailPct":      _trade_params.get("trail_pct"),
                "minScore":      _trade_params.get("min_score", 50.0),
            },
        },
        "selfCorrection": correction_state,
        "scanCoverage": _scan_coverage_fast(market),
        "validationPolicy": _validation_policy_payload(),
        "sourceFiles": source_files[:20],
        "items": filtered_items,
    }


_PS_ITEM_FALLBACK: dict[str, Any] = {
    "status": "ERROR",
    "riskStatus": "DATA_QUALITY_RISK",
    "isBlocked": False,
    "action": "WATCH_ONLY",
    "message": "Pattern strategy unavailable",
}


def _inject_pattern_strategy(items: list[dict[str, Any]], default_market: str) -> None:
    """각 item에 patternStrategy 필드가 없거나 None이면 패턴 분석 결과를 주입."""
    try:
        from app.engine.pattern_strategy import analyze as _ps_analyze
        from app.services import data_loader as _dl
    except Exception:
        for item in items:
            if not isinstance(item.get("patternStrategy"), dict):
                item["patternStrategy"] = _PS_ITEM_FALLBACK
        return

    for item in items:
        if isinstance(item.get("patternStrategy"), dict):
            continue
        sym = str(item.get("symbol", ""))
        mkt = str(item.get("market") or default_market)
        if mkt not in ("kr", "us"):
            mkt = "kr"
        try:
            df, _ = _dl._load_ohlcv(sym, mkt)
            if df is not None and not df.empty and len(df) >= 20:
                rows = df.to_dict("records")
                from app.engine.pattern_strategy import current_market_regime as _ps_regime, current_index_momentum as _ps_idxmom
                item["patternStrategy"] = _ps_analyze(sym, mkt, rows, market_regime=_ps_regime(mkt), index_mom60=_ps_idxmom(mkt))
            else:
                item["patternStrategy"] = {**_PS_ITEM_FALLBACK, "symbol": sym, "message": "Insufficient OHLCV data"}
        except Exception:
            item["patternStrategy"] = {**_PS_ITEM_FALLBACK, "symbol": sym}


def _recommendation_data_quality(market: str) -> dict[str, Any]:
    try:
        from app.engine import data_quality as _dq
        return _dq.data_quality(_market_norm(market), mode="quick")
    except Exception as exc:
        return {
            "status": "ERROR",
            "dataStatus": "ERROR",
            "killSwitch": True,
            "summary": f"data_quality unavailable: {exc!r}",
        }


def _recommendation_trade_safety(quality: dict[str, Any] | None) -> dict[str, Any]:
    quality = quality if isinstance(quality, dict) else {}
    status = str(quality.get("dataStatus") or quality.get("status") or "UNKNOWN").upper()
    blocked = bool(quality.get("killSwitch")) or status not in {"NORMAL", "OK"}
    reason = str(quality.get("summary") or quality.get("message") or f"dataStatus={status}")
    if blocked:
        return {"status": "BLOCKED", "reviewOnly": True, "isTradeBlocked": True, "reason": reason, "dataStatus": status}
    return {"status": "OK", "reviewOnly": False, "isTradeBlocked": False, "reason": "", "dataStatus": status}


def _apply_recommendation_trade_safety(payload: dict[str, Any], market: str) -> dict[str, Any]:
    quality = _recommendation_data_quality(market)
    safety = _recommendation_trade_safety(quality)
    payload["dataQuality"] = quality
    payload["tradeSafety"] = safety
    payload["reviewOnly"] = bool(safety.get("reviewOnly"))
    if not safety.get("isTradeBlocked"):
        return payload
    blocked_items: list[Any] = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            blocked_items.append(item)
            continue
        row = dict(item)
        row["isTradeBlocked"] = True
        existing_block = str(row.get("tradeBlockStatus") or "").upper()
        row["tradeBlockStatus"] = row.get("tradeBlockStatus") if existing_block not in {"", "OK", "NORMAL"} else "DATA_QUALITY_BLOCK"
        row["tradeBlockReason"] = row.get("tradeBlockReason") or safety.get("reason")
        row["reviewOnly"] = True
        row["dataStatus"] = row.get("dataStatus") or safety.get("dataStatus")
        row["dataQualityStatus"] = safety.get("dataStatus")
        blocked_items.append(row)
    payload["items"] = blocked_items
    payload["blockedCount"] = len([row for row in blocked_items if isinstance(row, dict) and row.get("isTradeBlocked")])
    return payload


def _load_strategy_win_rates() -> dict[str, Any]:
    """Load reports/strategy_win_rates.json. Returns {} on missing / parse error."""
    import json as _json
    try:
        p = _repo_root() / "reports" / "strategy_win_rates.json"
        return _json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        return {}


def _recommendation_performance_safety(market: str, mode: str, horizon: str) -> dict[str, Any]:
    try:
        norm_mode = _mode_norm(mode)
        norm_horizon = _horizon_norm(horizon)
        key = f"{norm_mode}_{norm_horizon}"

        # ── Primary source: strategy_win_rates.json (VTJ net win rate) ──────────
        swj = _load_strategy_win_rates()
        swj_min_samples = int(swj.get("minSamplesForUpdate") or 20)
        market_key = _market_norm(market)
        by_market = swj.get("byMarket") or {}
        market_rates = by_market.get(market_key) or {}
        # Existing snapshots before the market split have no byMarket key. Keep
        # them usable during rollout; once the key exists, never cross-calibrate.
        using_legacy_rates = not by_market
        if using_legacy_rates:
            market_rates = swj
        observed_rates = market_rates.get("observedWinRates") or {}
        observed_returns = market_rates.get("averageReturnPct") or {}
        has_observed_performance = key in observed_rates and observed_rates.get(key) is not None
        net_win_rate_raw = observed_rates.get(key) if has_observed_performance else None
        net_win_rate = round(float(net_win_rate_raw) * 100, 1) if net_win_rate_raw is not None else None
        net_win_rate_sample = int((market_rates.get("sampleCounts") or {}).get(key) or 0)
        expected_return_pct = _num(observed_returns.get(key), None) if has_observed_performance else None

        # ── Diagnostic source: validation CSV stats ───────────────────────────
        dashboard = _validation_dashboard_payload(_market_norm(market))
        stats = (dashboard.get("stats") or {}).get(key) or {}
        completed = int(_num(stats.get("completed"), 0) or 0)
        win_rate = _num(stats.get("winRate"), None)
        avg_return = _num(stats.get("avgReturn"), None)
        meaningful_completed = int(_num(stats.get("meaningfulCompleted"), 0) or 0)
        placeholder_count = int(_num(stats.get("placeholderCount"), 0) or 0)
        meaningful_win_rate = _num(stats.get("meaningfulWinRate"), None)
        meaningful_avg_return = _num(stats.get("meaningfulAvgReturn"), None)

        # ── Metric mismatch: VTJ net win rate vs CSV-based win rate ───────────
        # The two sources use fundamentally different "win" definitions:
        #   VTJ (swj)   → net_pnl > 0  (any positive close)
        #   Validation CSV → target_hit OR (close_exit AND pnl > 0)  (target-achievement rate)
        # A gap ≥ 10pp indicates metric definition mismatch, not performance signal.
        metric_mismatch_pp: float | None = None
        metric_definition_mismatch = False
        if net_win_rate is not None and meaningful_win_rate is not None:
            metric_mismatch_pp = round(net_win_rate - meaningful_win_rate, 1)
            metric_definition_mismatch = abs(metric_mismatch_pp) >= 10.0

        base: dict[str, Any] = {
            "mode": norm_mode,
            "horizon": norm_horizon,
            # Primary: VTJ net win rate
            "netWinRate": net_win_rate,
            "netWinRateSource": (
                "strategy_win_rates.json:observedWinRates:legacy"
                if has_observed_performance and using_legacy_rates
                else f"strategy_win_rates.json:byMarket.{market_key}.observedWinRates"
                if has_observed_performance
                else "market_performance_unavailable"
            ),
            "netWinRateSampleCount": net_win_rate_sample,
            "expectedReturnPct": expected_return_pct,
            "hasObservedPerformance": has_observed_performance,
            # Diagnostic: CSV-based metrics (NOT used for hard-block decisions)
            "completed": completed,
            "winRate": win_rate,
            "avgReturn": avg_return,
            "meaningfulCompleted": meaningful_completed,
            "placeholderCount": placeholder_count,
            "csvMetricWinRate": meaningful_win_rate,
            "meaningfulWinRate": meaningful_win_rate,   # backward-compat alias
            "meaningfulAvgReturn": meaningful_avg_return,
            "targetHitRate": None,                      # populated by diagnostics layer
            # Mismatch diagnosis
            "metricDefinitionMismatch": metric_definition_mismatch,
            "metricMismatchPp": metric_mismatch_pp,
            "sampleStatus": stats.get("sampleStatus") or _validation_sample_status(completed),
            "basis": dashboard.get("summary", {}).get("basis"),
        }

        def _ok(**extra: Any) -> dict[str, Any]:
            return {**base, "reviewOnly": False, "isTradeBlocked": False,
                    "isPerformanceHardBlocked": False, **extra}

        def _soft(status: str, reason: str, **extra: Any) -> dict[str, Any]:
            return {**base, "status": status, "performanceGateStatus": status,
                    "reviewOnly": True, "isTradeBlocked": False,
                    "isPerformanceHardBlocked": False, "reason": reason, **extra}

        def _block(status: str, reason: str) -> dict[str, Any]:
            return {**base, "status": status, "performanceGateStatus": status,
                    "reviewOnly": True, "isTradeBlocked": True,
                    "isPerformanceHardBlocked": True, "reason": reason}

        # ── Gate 0: placeholder contamination (COVERAGE_GAP) ─────────────────
        # Applies regardless of swj data quality — stale close_exit rows at
        # −0.09 % inflate completed but carry no real outcome signal.
        if completed >= 30 and meaningful_completed < 10:
            return _soft(
                "COVERAGE_GAP",
                f"{key} coverage gap: {placeholder_count}/{completed} rows are "
                f"same-day close_exit placeholders; only {meaningful_completed} "
                f"meaningful outcomes available",
            )

        # ── Gate 1: insufficient VTJ samples ─────────────────────────────────
        # Combos below minSamplesForUpdate use default (not measured) win rates —
        # blocking on default values would be a false signal.
        if not has_observed_performance or net_win_rate is None or net_win_rate_sample < swj_min_samples:
            return _soft(
                "INSUFFICIENT_SAMPLES",
                f"{key} measured performance unavailable or sample insufficient "
                f"({net_win_rate_sample}/{swj_min_samples} measured trades in VTJ)",
            )

        # ── Gate 2: metric definition mismatch ───────────────────────────────
        # When VTJ win rate and CSV target-hit rate diverge by ≥ 10 pp, the two
        # sources measure different things.  Hard-blocking on the CSV metric
        # would incorrectly penalise strategies with good net PnL but moderate
        # target-achievement rates.
        if metric_definition_mismatch:
            return _soft(
                "DATA_SOURCE_MISMATCH",
                f"{key} metric definition mismatch: "
                f"netWinRate={net_win_rate}% (VTJ) vs csvMetricWinRate={meaningful_win_rate}% "
                f"(target-hit rate) — gap={metric_mismatch_pp}pp ≥ 10pp; "
                f"성과 검증 대기 (CSV 기반 차단 보류)",
            )

        # ── Gate 3: genuine poor VTJ performance (all data-quality gates passed) ─
        # Only reaches here when: sufficient measured samples, consistent metrics.
        # A trade needs both an adequate observed hit rate and positive expectancy.
        if net_win_rate < 45.0 or expected_return_pct is None or expected_return_pct <= 0:
            return _block(
                "PERFORMANCE_BLOCKED",
                f"{key} does not pass the profit gate: netWinRate={net_win_rate}% "
                f"(minimum 45%), avgReturn={expected_return_pct}% (must be positive), "
                f"samples={net_win_rate_sample}",
            )

        return _ok(status="PERFORMANCE_OK", performanceGateStatus="PERFORMANCE_OK", reason="")

    except Exception as exc:
        return {
            "status": "CAUTION_PERFORMANCE_UNKNOWN",
            "performanceGateStatus": "CAUTION_PERFORMANCE_UNKNOWN",
            "reviewOnly": True,
            "isTradeBlocked": False,
            "isPerformanceHardBlocked": False,
            "reason": f"validation performance unavailable: {exc!r}",
            "mode": _mode_norm(mode),
            "horizon": _horizon_norm(horizon),
            "netWinRate": None,
            "netWinRateSource": "strategy_win_rates.json:observedWinRates",
            "netWinRateSampleCount": 0,
            "expectedReturnPct": None,
            "hasObservedPerformance": False,
            "completed": 0,
            "meaningfulCompleted": 0,
            "placeholderCount": 0,
            "winRate": None,
            "avgReturn": None,
            "csvMetricWinRate": None,
            "meaningfulWinRate": None,
            "meaningfulAvgReturn": None,
            "metricDefinitionMismatch": False,
            "metricMismatchPp": None,
            "sampleStatus": "UNKNOWN",
        }


def _apply_recommendation_performance_safety(payload: dict[str, Any], market: str, mode: str, horizon: str) -> dict[str, Any]:
    safety = _recommendation_performance_safety(market, mode, horizon)
    payload["performanceSafety"] = safety
    payload["reviewOnly"] = bool(payload.get("reviewOnly") or safety.get("reviewOnly"))

    # Global performance can conceal a losing bear/range implementation.  Load
    # the forward-only net-return evidence once for this payload and apply its
    # verdict per item after the item's current regime is known.
    try:
        from app.services import regime_performance_gate as _regime_perf
        regime_index = _regime_perf.build_index()
    except Exception:
        _regime_perf = None
        regime_index = None

    # The trader-skills playbook calls for breadth, macro posture and a
    # pre-trade checklist.  These are calculated only from local data and are
    # explicitly labelled as such; unavailable coverage cannot create a buy.
    try:
        from app.services import market_context_gate as _market_context
        hit, market_context = _ttl_get(f"public_market_context:{market}", 60)
        if not hit:
            market_context = _market_context.build_market_context(market)
            _ttl_set(f"public_market_context:{market}", market_context)
    except Exception as exc:
        _market_context = None
        market_context = {
            "version": "market-context-v1",
            "market": market,
            "status": "CASH_UNTIL_BREADTH_AVAILABLE",
            "recommendedExposureMultiplier": 0.0,
            "error": repr(exc),
        }
    payload["marketContext"] = market_context

    perf_status = str(safety.get("status") or "").upper()
    is_coverage_gap = perf_status == "COVERAGE_GAP"
    is_hard_blocked = bool(safety.get("isPerformanceHardBlocked") or safety.get("isTradeBlocked"))

    def _annotate(item: dict[str, Any], fallback_applied: bool) -> None:
        item["performanceGateStatus"] = safety.get("performanceGateStatus") or safety.get("status")
        item["isPerformanceHardBlocked"] = is_hard_blocked
        item["netWinRate"] = safety.get("netWinRate")
        item["netWinRateSampleCount"] = safety.get("netWinRateSampleCount")
        item["csvMetricWinRate"] = safety.get("csvMetricWinRate")
        item["metricDefinitionMismatch"] = safety.get("metricDefinitionMismatch")
        item["metricMismatchPp"] = safety.get("metricMismatchPp")
        item["performanceWinRate"] = safety.get("winRate")
        item["performanceSample"] = safety.get("completed")
        item["performanceMeaningfulSample"] = safety.get("meaningfulCompleted")
        item["performanceFallbackApplied"] = fallback_applied
        if _regime_perf is not None:
            regime_gate = _regime_perf.evaluate(
                market,
                mode,
                horizon,
                item.get("regime") or item.get("marketRegime"),
                index=regime_index,
            )
        else:
            regime_gate = {
                "status": "REGIME_PERFORMANCE_UNAVAILABLE",
                "isTradeBlocked": True,
                "reason": "Regime performance evidence is unavailable; do not publish an executable trade.",
            }
        item["regimePerformanceGate"] = regime_gate
        item["regimePerformanceGateStatus"] = regime_gate.get("status")
        item["isRegimePerformanceBlocked"] = bool(regime_gate.get("isTradeBlocked"))
        if not isinstance(item.get("tradePlan"), dict):
            try:
                from app.services.regime_trade_plan import build_trade_plan
                item["tradePlan"] = build_trade_plan(item, market=market, mode=mode, horizon=horizon)
            except Exception:
                item["tradePlan"] = {"status": "WATCH", "reasonCodes": ["TRADE_PLAN_UNAVAILABLE"]}
        item["marketContext"] = market_context
        if _market_context is not None:
            item["preTradeGate"] = _market_context.pre_trade_gate(item, market_context)
        else:
            item["preTradeGate"] = {
                "version": "pre-trade-gate-v1",
                "status": "NO_TRADE",
                "isTradeBlocked": True,
                "reasonCodes": ["MARKET_CONTEXT_UNAVAILABLE"],
                "maxExposureMultiplier": 0.0,
                "manualReviewRequired": True,
            }
        # Rigorous per-pattern edge tier from the walk-forward edge map, so a
        # proven-edge setup (e.g. ASCENDING_TRIANGLE in a bull regime) is
        # surfaced while survivorship-inflated patterns are labelled NONE rather
        # than trusted. Annotation only — it does not silently re-rank.
        try:
            from app.services import pattern_edge_map as _pem
            _ps = item.get("patternStrategy") if isinstance(item.get("patternStrategy"), dict) else {}
            _pat = _ps.get("geometricPattern") or _ps.get("primaryPattern")
            _reg = item.get("regime") or item.get("marketRegime") or _ps.get("marketRegime")
            item["patternEdge"] = _pem.edge_for(_pat, _reg, item.get("market") or market)
        except Exception:
            item["patternEdge"] = {"tier": "UNKNOWN", "multiplier": 1.0}

    if not is_hard_blocked:
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            _annotate(item, fallback_applied=is_coverage_gap)
            # COVERAGE_GAP only: downgrade "오늘 진입" → "관찰"
            # (DATA_SOURCE_MISMATCH keeps the label — netWinRate is actually good)
            if is_coverage_gap and str(item.get("decisionBucket") or "") == "오늘 진입":
                item["decisionBucketOriginal"] = "오늘 진입"
                item["decisionBucket"] = "관찰"
        return payload

    blocked_items: list[Any] = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            blocked_items.append(item)
            continue
        row = dict(item)
        _annotate(row, fallback_applied=False)
        if not row.get("isTradeBlocked"):
            row["isTradeBlocked"] = True
            row["tradeBlockStatus"] = "PERFORMANCE_GATE_BLOCK"
            row["tradeBlockReason"] = safety.get("reason")
        row["reviewOnly"] = True
        blocked_items.append(row)
    payload["items"] = blocked_items
    payload["blockedCount"] = len([r for r in blocked_items if isinstance(r, dict) and r.get("isTradeBlocked")])
    return payload


PUBLIC_QUANT_POLICY = {
    "minStrategyCompleted": 30,
    "minStrategyWinRatePct": 40.0,
    "minStrategyAvgReturnPct": 0.0,
    "minExpectedValuePct": 0.5,
    "minRiskReward": 1.5,
    "minCalibratedWinRatePct": 45.0,
    "minCalibrationCount": 30,
    # ── 라이브 실측 게이트 자동 승격 ────────────────────────────────────
    # 라이브 정산 표본이 이만큼(유효표본) 쌓인 셀은 게이트 소스를 백테스트에서
    # 라이브 실측으로 **자동 전환**한다. 사람이 스위치를 올릴 필요가 없다.
    "minLiveCalibrationEffN": 30.0,
    # 라이브로 전환되면 절대 기준(45%)을 쓰지 않는다. 그 45%는 낙관적인
    # 백테스트 분포(44~55%)에 맞춰진 값이라, 라이브 실측(전체 17%대)에 대면
    # 게이트가 아니라 영구 정지 스위치가 된다.
    # 대신 **그 종목의 손익비로 계산한 손익분기 승률 + 마진**을 요구한다.
    #   손익분기 = 1/(1+RR)  (RR 3.0이면 25%)
    # 이러면 기준이 종목마다 자동으로 맞춰지고, 내가 임의의 숫자를 정할 필요도 없다.
    "liveWinRateMarginPct": 5.0,
    "maxSingleTradeRiskPct": 0.5,
    "maxPositionWeightPct": 10.0,
}


def _breakeven_win_rate_pct(rr: float | None) -> float | None:
    """손익비 RR에서 손익분기 승률(%). RR 3.0 → 25.0"""
    if rr is None or rr <= 0:
        return None
    return 100.0 / (1.0 + float(rr))


def _calc_risk_reward(item: dict[str, Any]) -> float | None:
    existing = _num(item.get("rrActual"), None)
    if existing is not None and existing > 0:
        return round(existing, 2)
    entry = _num(item.get("entry") or item.get("entryPrice"), None)
    stop = _num(item.get("stop") or item.get("stopPrice"), None)
    target = _num(item.get("target") or item.get("targetPrice"), None)
    if entry is None or stop is None or target is None or entry <= 0:
        return None
    downside = abs(entry - stop)
    upside = target - entry
    if downside <= 0 or upside <= 0:
        return None
    return round(upside / downside, 2)


def _position_plan(item: dict[str, Any], cash: float, actionable: bool) -> dict[str, Any]:
    policy = PUBLIC_QUANT_POLICY
    entry = _num(item.get("entry") or item.get("entryPrice") or item.get("currentPrice"), None)
    stop = _num(item.get("stop") or item.get("stopPrice"), None)
    current = _num(item.get("currentPrice") or entry, None)
    if not actionable or cash <= 0 or entry is None or stop is None or entry <= 0 or current is None or current <= 0:
        return {
            "status": "NO_POSITION",
            "suggestedCapital": 0,
            "suggestedWeightPct": 0,
            "suggestedShares": 0,
            "maxLossPctOfPortfolio": 0,
            "basis": "blocked or insufficient price/stop data",
        }

    risk_pct = abs(entry - stop) / entry * 100.0
    if risk_pct <= 0:
        return {
            "status": "NO_POSITION",
            "suggestedCapital": 0,
            "suggestedWeightPct": 0,
            "suggestedShares": 0,
            "maxLossPctOfPortfolio": 0,
            "basis": "invalid stop distance",
        }

    risk_budget = cash * (float(policy["maxSingleTradeRiskPct"]) / 100.0)
    max_capital_by_risk = risk_budget / (risk_pct / 100.0)
    max_capital_by_weight = cash * (float(policy["maxPositionWeightPct"]) / 100.0)
    suggested_capital = max(0.0, min(max_capital_by_risk, max_capital_by_weight, cash))
    pre_trade = item.get("preTradeGate") if isinstance(item.get("preTradeGate"), dict) else {}
    exposure_multiplier = _num(pre_trade.get("maxExposureMultiplier"), 1.0)
    exposure_multiplier = min(1.0, max(0.0, exposure_multiplier if exposure_multiplier is not None else 1.0))
    suggested_capital *= exposure_multiplier
    suggested_shares = int(suggested_capital // current) if current > 0 else 0
    return {
        "status": "RISK_CAPPED",
        "suggestedCapital": round(suggested_capital, 2),
        "suggestedWeightPct": round(suggested_capital / cash * 100.0, 2) if cash > 0 else 0,
        "suggestedShares": suggested_shares,
        "entry": round(entry, 4),
        "stop": round(stop, 4),
        "riskPctFromEntry": round(risk_pct, 2),
        "maxLossPctOfPortfolio": float(policy["maxSingleTradeRiskPct"]),
        "marketExposureMultiplier": exposure_multiplier,
        "basis": "position size capped by stop-distance risk, portfolio weight, and local breadth/macro exposure guard",
    }


def _public_quant_verdict(item: dict[str, Any], performance: dict[str, Any], trade_safety: dict[str, Any], cash: float) -> dict[str, Any]:
    policy = PUBLIC_QUANT_POLICY
    reasons: list[str] = []
    cautions: list[str] = []

    if bool(trade_safety.get("isTradeBlocked")) or str(trade_safety.get("status") or "").upper() == "BLOCKED":
        reasons.append(str(trade_safety.get("reason") or "data quality block"))
    elif bool(trade_safety.get("reviewOnly")):
        reasons.append(str(trade_safety.get("reason") or "data quality caution"))

    perf_status = str(performance.get("status") or performance.get("performanceGateStatus") or "").upper()
    is_perf_hard_blocked = bool(performance.get("isPerformanceHardBlocked"))
    # Strategy performance verdict is fully delegated to _recommendation_performance_safety:
    #   PERFORMANCE_OK / PERFORMANCE_BLOCKED / DATA_SOURCE_MISMATCH / INSUFFICIENT_SAMPLES / COVERAGE_GAP
    # Any non-OK status is review-only data, never an executable trade candidate.
    perf_ok = perf_status in {"PERFORMANCE_OK", "OK", ""}
    data_uncertain = not is_perf_hard_blocked and not perf_ok

    if is_perf_hard_blocked:
        reasons.append(str(performance.get("reason") or perf_status))
    elif data_uncertain:
        reasons.append(
            f"전략 검증 데이터 부족 ({perf_status}"
            f" — netWinRate: {performance.get('netWinRate')}%"
            f", samples: {performance.get('netWinRateSampleCount', 0)}건)"
        )
    # PERFORMANCE_OK → no additional action needed (gate already verified)

    ev = _num(item.get("expectedValue") or item.get("ev"), None)
    if ev is None:
        # ev=None means the expectedValue column is absent from the KR recommendation
        # CSV — this is a schema gap, not a genuine EV failure.  Treat as caution unless
        # performance is fully verified (PERFORMANCE_OK with adequate sample).
        if not perf_ok or data_uncertain:
            cautions.append("expected value not available (스키마 미포함)")
        else:
            reasons.append(f"expected value below gate ({ev}%)")
    elif ev < float(policy["minExpectedValuePct"]):
        reasons.append(f"expected value below gate ({ev}%)")

    rr = _calc_risk_reward(item)
    if rr is None or rr < float(policy["minRiskReward"]):
        reasons.append(f"risk/reward below gate ({rr})")

    item_status = str(item.get("dataStatus") or item.get("priceDataStatus") or "").upper()
    if item_status and item_status not in {"NORMAL", "OK", "PREVIOUS_CLOSE_BASIS"}:
        reasons.append(f"item data status is {item_status}")

    calibration_count = int(_num(item.get("calibrationCount"), 0) or 0)
    calibrated_wr = _num(item.get("calibratedWinRate"), None)
    live_wr = _num(item.get("liveCalibratedWinRate"), None)
    live_effn = _num(item.get("liveCalibrationEffN"), 0) or 0.0

    # 라이브 실측 표본이 충분히 쌓인 셀은 자동으로 라이브를 게이트 소스로 쓴다.
    # 표본이 모자라면 예전대로 백테스트 소스를 쓴다 → 시간이 지나 표본이
    # 쌓이는 것만으로 게이트가 저절로 정직해진다(사람 개입 없음).
    if live_wr is not None and live_effn >= float(policy["minLiveCalibrationEffN"]):
        breakeven = _breakeven_win_rate_pct(rr)
        required = (
            breakeven + float(policy["liveWinRateMarginPct"])
            if breakeven is not None
            else float(policy["minCalibratedWinRatePct"])
        )
        item["calibrationGateSource"] = "LIVE_SETTLED"
        item["calibrationGateRequiredPct"] = round(required, 1)
        item["calibrationGateEffN"] = round(live_effn, 1)
        if live_wr < required:
            reasons.append(
                f"live win rate below breakeven gate ({live_wr}% < {required:.1f}% "
                f"= RR {rr} 손익분기 + {policy['liveWinRateMarginPct']}%p, effN {live_effn:.1f})"
            )
    else:
        item["calibrationGateSource"] = "BACKTEST" if calibrated_wr is not None else "NONE"
        item["calibrationGateEffN"] = round(live_effn, 1)
        if calibration_count < int(policy["minCalibrationCount"]):
            cautions.append(f"calibration sample low ({calibration_count}/{policy['minCalibrationCount']})")
        elif calibrated_wr is None or calibrated_wr < float(policy["minCalibratedWinRatePct"]):
            reasons.append(f"calibrated win rate below gate ({calibrated_wr}%)")

    if item.get("isTradeBlocked"):
        reasons.append(str(item.get("tradeBlockReason") or item.get("tradeBlockStatus") or "item trade block"))

    regime_performance = item.get("regimePerformanceGate") if isinstance(item.get("regimePerformanceGate"), dict) else {}
    if bool(regime_performance.get("isTradeBlocked")):
        reasons.append(str(regime_performance.get("reason") or regime_performance.get("status") or "regime performance gate"))

    pre_trade = item.get("preTradeGate") if isinstance(item.get("preTradeGate"), dict) else {}
    if bool(pre_trade.get("isTradeBlocked")):
        reason_codes = pre_trade.get("reasonCodes") if isinstance(pre_trade.get("reasonCodes"), list) else []
        reasons.append("pre-trade gate: " + (", ".join(str(code) for code in reason_codes) or "BLOCKED"))

    unique_reasons = [r for i, r in enumerate(reasons) if r and r not in reasons[:i]]
    unique_cautions = [r for i, r in enumerate(cautions) if r and r not in cautions[:i]]
    actionable = not unique_reasons
    position = _position_plan(item, cash, actionable)
    if actionable:
        status = "TRADE_CANDIDATE"
        label = "매매 가능 후보"
        review_only = False
    elif unique_reasons:
        status = "NO_TRADE"
        label = "거래 금지"
        review_only = True
    else:
        status = "REVIEW_ONLY"
        label = "검토 전용"
        review_only = True

    return {
        "status": status,
        "label": label,
        "reviewOnly": review_only,
        "reasons": unique_reasons,
        "cautions": unique_cautions,
        "scoreInputs": {
            "performanceGateStatus": perf_status,
            "netWinRate": performance.get("netWinRate"),
            "netWinRateSampleCount": performance.get("netWinRateSampleCount"),
            "csvMetricWinRate": performance.get("csvMetricWinRate"),
            "metricDefinitionMismatch": performance.get("metricDefinitionMismatch"),
            "expectedValue": ev,
            "riskReward": rr,
            "calibratedWinRate": calibrated_wr,
            "calibrationCount": calibration_count,
            "regimePerformanceGateStatus": regime_performance.get("status"),
            "regimePerformanceSampleCount": regime_performance.get("sampleCount"),
            "regimePerformanceAverageNetReturnPct": regime_performance.get("averageNetReturnPct"),
            "marketExposureMultiplier": pre_trade.get("maxExposureMultiplier"),
            "preTradeGateStatus": pre_trade.get("status"),
        },
        "positionPlan": position,
        "policy": policy,
    }


def _apply_public_quant_trader_policy(payload: dict[str, Any], cash: float) -> dict[str, Any]:
    performance = payload.get("performanceSafety") if isinstance(payload.get("performanceSafety"), dict) else {}
    trade_safety = payload.get("tradeSafety") if isinstance(payload.get("tradeSafety"), dict) else {}
    items: list[Any] = []
    actionable_count = 0
    review_count = 0
    blocked_count = 0
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            items.append(item)
            continue
        row = dict(item)
        verdict = _public_quant_verdict(row, performance, trade_safety, cash)
        row["quantTraderVerdict"] = verdict
        row["publicTradeStatus"] = verdict["status"]
        row["publicTradeLabel"] = verdict["label"]
        row["positionPlan"] = verdict["positionPlan"]
        if verdict["status"] == "TRADE_CANDIDATE":
            actionable_count += 1
            row["reviewOnly"] = False
        elif verdict["status"] == "NO_TRADE":
            blocked_count += 1
            row["isTradeBlocked"] = True
            row["tradeBlockStatus"] = row.get("tradeBlockStatus") or "PUBLIC_QUANT_GATE_BLOCK"
            row["tradeBlockReason"] = "; ".join(verdict["reasons"][:3])
            row["reviewOnly"] = True
        else:
            review_count += 1
            row["reviewOnly"] = True
        items.append(row)

    payload["items"] = items
    payload["blockedCount"] = len([row for row in items if isinstance(row, dict) and row.get("isTradeBlocked")])
    payload["quantTraderPolicy"] = {
        "status": "OK" if actionable_count > 0 else "NO_ACTIONABLE_TRADES",
        "label": "매매 가능 후보 있음" if actionable_count > 0 else "오늘 실전 매매 후보 없음",
        "actionableCount": actionable_count,
        "reviewOnlyCount": review_count,
        "blockedCount": blocked_count,
        "policy": PUBLIC_QUANT_POLICY,
        "basis": "public-service gate: data quality, strategy validation, expected value, risk/reward, calibration, and position risk",
    }
    payload["reviewOnly"] = bool(payload.get("reviewOnly") or actionable_count == 0)
    return payload


def _apply_low_atr_next_open_guard(items: list[dict[str, Any]], market: str) -> None:
    """KR_NEXT_OPEN_LOW_ATR_GUARD v1 -- the only narrowly-scoped, validated guard from
    docs/validation/low_atr_next_open_guard_validation.json. Runs LAST (after trade-safety,
    performance-safety, and the public quant trader policy) so it only touches items that
    still carry the "오늘 진입" (buy-today / NEXT_OPEN-fill) decisionBucket once every other
    gate has already had a chance to block/relabel them.

    Scope: market=KR only, decisionBucket=="오늘 진입" (equivalent to entry_type NEXT_OPEN --
    see virtual_trade_journal.py's `_entry_type()`), atr14Pct (computed fresh from OHLCV here,
    since the KR recommendation CSVs do not carry an atr14 column) below the validated
    bottom-tercile cutoff. Never applies to US or to HIGH_ATR KR items, and is not a
    MARKET_GAP-based rule (that was evaluated and explicitly rejected).

    Does not exclude candidates, does not touch finalRankScore/quantScore, does not change
    entry/target/stop prices, and does not change which symbols appear in the universe --
    only decisionBucket/buyTiming and the new originalAction/adjustedAction/
    actionAdjustmentReason/lowAtrNextOpenGuardApplied/lowAtrNextOpenGuardVersion fields."""
    from app.services import data_loader as _dl
    from app.services import low_atr_next_open_guard as _latr

    for item in items:
        if not isinstance(item, dict):
            continue
        bucket = str(item.get("decisionBucket") or "")
        item_market = str(item.get("market") or market or "").lower()
        eligible = (
            item_market == "kr"
            and bucket == _latr.TODAY_ENTRY_BUCKET
            and not item.get("isTradeBlocked")
        )
        atr_pct: float | None = None
        if eligible:
            sym = str(item.get("symbol", ""))
            try:
                df, _ = _dl._load_ohlcv(sym, "kr")
                if df is not None and not df.empty and len(df) > 14:
                    atr_pct = _latr.compute_atr14_pct(
                        df["high"].astype(float).tolist(),
                        df["low"].astype(float).tolist(),
                        df["close"].astype(float).tolist(),
                    )
            except Exception:
                atr_pct = None
        result = _latr.apply_live_guard(item_market, bucket, str(item.get("buyTiming") or ""), atr_pct if eligible else None)
        item["originalAction"] = result["originalAction"]
        item["adjustedAction"] = result["adjustedAction"]
        item["actionAdjustmentReason"] = result["actionAdjustmentReason"]
        item["lowAtrNextOpenGuardApplied"] = result["appliedGuard"]
        item["lowAtrNextOpenGuardVersion"] = _latr.GUARD_VERSION
        if result["appliedGuard"]:
            item["decisionBucket"] = result["decisionBucket"]
            item["buyTiming"] = result["buyTiming"]
            item["action"] = result["decisionBucket"]


def _precomputed_cache_rows(market: str, mode: str, horizon: str) -> list[dict[str, Any]]:
    """Read the lightweight generator cache; never invoke live scoring on a page read."""
    path = _repo_root() / "reports" / "reco_cache" / f"{market}_{mode}_{horizon}.json"
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        rows = payload.get("items") if isinstance(payload, dict) else None
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    except Exception:
        return []


def _precomputed_observation_fallback(market: str, mode: str, horizon: str, limit: int) -> dict[str, Any]:
    """Expose fresh-price review candidates when the publishable CSV is empty.

    This is deliberately not a fallback to a buy recommendation: cached candidates
    are shown only as observations, are excluded from the virtual-trade ledger,
    and keep an explicit block reason.  It prevents an empty primary screen from
    hiding all research while preserving the market/performance entry gates.
    """
    try:
        from app.services import final_engine
    except Exception:
        return {"items": [], "count": 0}
    quotes = _quote_index(market)
    rows: list[dict[str, Any]] = []
    for raw in _precomputed_cache_rows(market, mode, horizon):
        symbol = _symbol(raw, market)
        quote = quotes.get(symbol, {})
        current = _num(_text(quote, PRICE_KEYS, ""))
        # A cache row without a current snapshot must not be surfaced as a
        # supposedly current observation.
        ev = _num(raw.get("expectedValue"))
        if not (current and current > 0 and ev is not None and ev > 0):
            continue
        row = final_engine._reconcile_precomputed_price_plan(dict(raw), {"currentPrice": current}, market)
        row.update({
            "market": _market_norm(market),
            "symbol": symbol,
            "mode": mode,
            "horizon": horizon,
            "recommended": False,
            "observationOnly": True,
            "reviewOnly": True,
            "isTradeBlocked": True,
            "entryAllowed": False,
            "decisionBucket": "관찰",
            "timingLabel": row.get("timingLabel") or "다음 생성 주기 재확인",
            "tradeBlockStatus": row.get("tradeBlockStatus") or "PUBLISHABLE_SET_EMPTY",
            "tradeBlockReason": row.get("tradeBlockReason") or "현재 시장·성과 게이트를 통과한 실행 추천은 없으며, 이 후보는 관찰 전용입니다.",
            "observationSource": "PRECOMPUTED_RESEARCH_CACHE",
        })
        rows.append(row)
    rows.sort(key=lambda item: (_num(item.get("expectedValue")) or 0.0, _num(item.get("finalRankScore")) or 0.0), reverse=True)
    return {
        "status": "OK" if rows else "NO_DATA",
        "market": _market_norm(market),
        "mode": mode,
        "horizon": horizon,
        "items": rows[:limit],
        "count": min(len(rows), limit),
        "observationFallback": True,
        "observationOnlyCount": min(len(rows), limit),
        "sourceFiles": ["reports/reco_cache (review-only)"] if rows else [],
    }


def _recommendations_payload(market: str, mode: str, horizon: str, cash: float, limit: int, watch_only: bool,
                             *, record_ledger: bool = True, strict_ledger: bool = False) -> dict[str, Any]:
    normalized_market = _market_norm(market)
    normalized_mode = _mode_norm(mode)
    normalized_horizon = _horizon_norm(horizon)
    _ver = _reco_file_version(normalized_market, normalized_mode, normalized_horizon)
    payload = json.loads(json.dumps(_recommendations_payload_cached(market, mode, horizon, limit, watch_only, _ver), ensure_ascii=False))
    if not payload.get("items"):
        payload = _precomputed_observation_fallback(normalized_market, normalized_mode, normalized_horizon, limit)
        if not payload.get("items"):
            # An empty current recommendation set is fail-closed, but it is not
            # an application error. Do not manufacture a candidate from it.
            payload["status"] = "NO_DATA"
            payload["reviewOnly"] = True
            payload["tradeSafety"] = {
                "status": "NO_DATA",
                "reviewOnly": True,
                "isTradeBlocked": True,
                "reason": "No current recommendation passed the market and EV gates.",
            }
            payload["performanceSafety"] = {
                "status": "NO_DATA",
                "reviewOnly": True,
                "isTradeBlocked": True,
                "reason": "No candidate is available for performance-gate evaluation.",
            }
            payload["noDataReason"] = "MARKET_OR_EXPECTED_VALUE_GATE"
            return payload
        payload["noDataReason"] = "MARKET_OR_EXPECTED_VALUE_GATE"
        payload["marketGateMessage"] = "실행 추천은 없지만, 아래 후보는 최신 가격 기준으로 관찰할 수 있습니다."
    if payload.get("observationFallback"):
        # A display-only fallback must remain quick.  It is already denied by
        # construction, so running pattern scans, virtual-ledger writes and the
        # full performance/governor stack cannot make it safer; it only makes a
        # no-entry screen slow.
        reason = "현재 시장·성과 게이트를 통과한 실행 추천은 없습니다. 관찰 후보는 다음 생성 주기에 다시 검증됩니다."
        payload.update({
            "status": "OK",
            "reviewOnly": True,
            "entryAllowed": False,
            "recommendationActionable": False,
            "tradeSafety": {"status": "BLOCKED", "reviewOnly": True, "isTradeBlocked": True, "reason": reason},
            "performanceSafety": {"status": "OBSERVATION_ONLY", "reviewOnly": True, "isTradeBlocked": True, "reason": reason},
            "quantTraderPolicy": {"status": "NO_ACTIONABLE_TRADES", "label": "오늘 실전 매매 후보 없음", "actionableCount": 0,
                                  "reviewOnlyCount": len(payload.get("items") or []), "blockedCount": len(payload.get("items") or []),
                                  "basis": "cache-backed observation only; never added to paper or live execution"},
        })
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            item["publicTradeStatus"] = "NO_TRADE"
            item["publicTradeLabel"] = "관찰 전용"
            item["isTradeBlocked"] = True
            item["reviewOnly"] = True
            item["entryAllowed"] = False
            item["positionPlan"] = {"status": "NO_POSITION", "suggestedWeightPct": 0, "suggestedShares": 0}
            item["tradeBlockReason"] = item.get("tradeBlockReason") or reason
        from app.services.recommendation_contract import attach_execution_plans
        return attach_execution_plans(json.loads(json.dumps(payload, ensure_ascii=False)))
    try:
        if record_ledger and not payload.get("observationFallback"):
            prediction_ids = _record_virtual_ledger(payload.get("items", []), "api/final/recommendations")
            if strict_ledger:
                payload["ledgerPredictionIds"] = prediction_ids
    except Exception:
        if strict_ledger:
            raise
    _inject_pattern_strategy(payload.get("items", []), normalized_market)
    if normalized_market in {"kr", "us"}:
        payload = _apply_recommendation_trade_safety(payload, normalized_market)
        payload = _apply_recommendation_performance_safety(payload, normalized_market, normalized_mode, normalized_horizon)
        payload = _apply_public_quant_trader_policy(payload, cash)
        from app.services.quant_operating_governor import apply_entry_authority

        payload = apply_entry_authority(payload, normalized_market)
    try:
        _apply_low_atr_next_open_guard(payload.get("items", []), normalized_market)
    except Exception:
        pass
    from app.services.recommendation_contract import attach_execution_plans
    return attach_execution_plans(json.loads(json.dumps(payload, ensure_ascii=False)))


def _pct_gap(current: float, level: float) -> float | None:
    if current <= 0 or level <= 0:
        return None
    return round((level - current) / current * 100.0, 2)


def _signed_pct_text(value: float | None) -> str:
    if value is None:
        return "-"
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.2f}%"


def _intraday_status(item: dict[str, Any]) -> tuple[str, str]:
    current = _num(item.get("currentPrice"))
    entry = _num(item.get("entry"))
    stop = _num(item.get("stop"))
    target = _num(item.get("target"))
    if current <= 0:
        return "현재가 없음", "현재가 수집이 필요합니다."
    if entry > 0 and abs(current - entry) / entry <= 0.02:
        return "진입 임박", "진입가 2% 이내입니다."
    if entry > 0 and current > entry * 1.02:
        if target > 0 and current >= target:
            return "목표 도달", "현재가가 목표가 이상입니다."
        if target > 0 and current >= target * 0.985:
            return "목표 접근", "목표가 1.5% 이내입니다."
        if stop > 0 and current <= stop * 1.015:
            return "손절 접근", "진입 후 기준이라면 손절가 1.5% 이내입니다."
        return "진입가 상회", "추격 매수보다 눌림 확인이 필요합니다."
    if entry > 0 and current < entry * 0.98:
        return "관망", "현재가가 진입가보다 낮아 조건 충족을 기다립니다."
    if stop > 0 and current <= stop * 1.015:
        return "손절 접근", "손절가 1.5% 이내입니다."
    return "관망", "현재가와 기준 가격을 확인 중입니다."


def _intraday_payload(market: str, mode: str, horizon: str, limit: int) -> dict[str, Any]:
    payload = _recommendations_payload(market, mode, horizon, 0, limit, False)
    items: list[dict[str, Any]] = []
    for raw in payload.get("items", []) or []:
        item = dict(raw)
        current = _num(item.get("currentPrice"))
        entry = _num(item.get("entry"))
        stop = _num(item.get("stop"))
        target = _num(item.get("target"))
        entry_gap = _pct_gap(current, entry)
        stop_gap = _pct_gap(current, stop)
        target_gap = _pct_gap(current, target)
        status, reason = _intraday_status(item)
        item.update({
            "intradayStatus": status,
            "intradayReason": reason,
            "entryDistancePct": entry_gap,
            "entryDistanceText": _signed_pct_text(entry_gap),
            "stopDistancePct": stop_gap,
            "stopDistanceText": _signed_pct_text(stop_gap),
            "targetDistancePct": target_gap,
            "targetDistanceText": _signed_pct_text(target_gap),
            "priceGapWarning": bool(entry_gap is not None and abs(entry_gap) >= 20),
            "priceSource": item.get("priceSource") or "",
            "recommendationSource": item.get("source") or "",
        })
        items.append(item)
    payload["items"] = items
    payload["reportType"] = "intraday"
    payload["description"] = "현재가 기준 진입/손절/목표 접근도"
    return payload


_audit_cache: dict[str, Any] | None = None
_audit_cache_time: float = 0.0
_AUDIT_CACHE_TTL = 30.0  # 30초 캐시


def _audit_payload() -> dict[str, Any]:
    import time
    global _audit_cache, _audit_cache_time
    now = time.monotonic()
    if _audit_cache is not None and now - _audit_cache_time < _AUDIT_CACHE_TTL:
        return _audit_cache

    repo = _repo_root()
    reports = repo / "reports"
    data = repo / "data"

    # 알려진 경로만 직접 체크 — node_modules 등 무거운 디렉토리 스캔 금지
    def _direct_check(paths: list[Path]) -> tuple[list[Path], int]:
        found = [p for p in paths if p.exists() and p.is_file() and p.stat().st_size > 0]
        found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        rows = len(_read_csv(found[0], 500)) if found else 0
        return found, rows

    def _glob_scoped(base: Path, pattern: str, limit: int = 10) -> list[Path]:
        """node_modules, .next 제외한 스코프 내 글로브"""
        if not base.exists():
            return []
        found = []
        for p in base.glob(pattern):
            if p.is_file() and p.stat().st_size > 0:
                parts = p.parts
                if any(x in parts for x in ("node_modules", ".next", "__pycache__", "backups", "logs")):
                    continue
                found.append(p)
            if len(found) >= limit:
                break
        return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)

    specs: dict[str, list[Path]] = {
        "candidateKR": _glob_scoped(reports, "mone_v36_final_recommendations_kr_*.csv", 9)
                       or _glob_scoped(repo, "candidate_universe_kr.csv", 2),
        "candidateUS": _glob_scoped(reports, "mone_v36_final_recommendations_us_*.csv", 9)
                       or _glob_scoped(repo, "candidate_universe_us.csv", 2),
        "watchlist":   [p for p in [repo / "watchlist_kr_growth.csv", repo / "watchlist_us_growth.csv",
                                    repo / "watchlist_kr.csv", repo / "watchlist_us.csv",
                                    data / "watchlist_kr.csv", data / "watchlist_us.csv"] if p.exists()],
        "ohlcv":       _glob_scoped(data / "market" / "ohlcv", "kr_*_daily.csv", 5),
        "companyKR":   _glob_scoped(reports, "*company*kr*.csv", 3) + _glob_scoped(data, "*company*kr*.csv", 3),
        "companyUS":   _glob_scoped(reports, "*company*us*.csv", 3) + _glob_scoped(data, "*company*us*.csv", 3),
        "virtual":     [p for p in [reports / "virtual_prediction_ledger.csv",
                                    reports / "virtual_validation_results.csv"] if p.exists()],
        "predictions": [p for p in [repo / "predictions.csv", data / "history" / "prediction_history.csv"] if p.exists()],
        "news":        _glob_scoped(data / "news", "*.csv", 3) + _glob_scoped(reports, "*news*.csv", 3),
        "disclosures": _glob_scoped(data / "disclosures", "*.csv", 3),
    }

    items: list[dict[str, Any]] = []
    for name, paths in specs.items():
        newest = paths[0] if paths else None
        rows = len(_read_csv(newest, 200)) if newest and newest.suffix.lower() == ".csv" else (1 if newest else 0)
        items.append({
            "name": name,
            "status": "OK" if paths else "NO_DATA",
            "path": _safe_rel(newest) if newest else "",
            "count": rows,
            "fileCount": len(paths),
            "modified": datetime.fromtimestamp(newest.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S") if newest else "",
        })

    result = {
        "status": "OK",
        "root": str(repo),
        "cachedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "searchRoots": [str(reports), str(data)],
        "items": items,
    }
    _audit_cache = result
    _audit_cache_time = now
    return result


def _github_payload() -> dict[str, Any]:
    app_root = _app_root()
    repo = app_root if (app_root / ".git").exists() else app_root.parent
    is_repo = (repo / ".git").exists()
    branch = ""
    remote = ""
    if is_repo:
        try:
            branch = subprocess.check_output(["git", "branch", "--show-current"], cwd=repo, text=True, stderr=subprocess.DEVNULL).strip()
        except Exception:
            pass
        try:
            remote = subprocess.check_output(["git", "remote", "-v"], cwd=repo, text=True, stderr=subprocess.DEVNULL).strip().splitlines()[0]
        except Exception:
            pass
    return {"status": "OK", "isGitRepo": is_repo, "branch": branch, "remote": remote, "root": str(repo)}


def _safe_payload(fn: Callable[[], dict[str, Any]], endpoint: str) -> dict[str, Any]:
    try:
        return fn()
    except Exception as exc:
        return {
            "status": "ERROR",
            "error": f"{type(exc).__name__}: {exc}",
            "endpoint": endpoint,
            "appRoot": str(_app_root()),
            "searchRoots": [str(path) for path in _search_roots()],
            "items": [],
            "count": 0,
        }


# __HOLDINGS_WATCHLIST_EDITOR_PATCH__
def _editable_csv_path(kind: str, market: str) -> Path:
    market_key = _market_norm(market)
    if market_key == "all":
        market_key = "kr"
    filename = f"{'holdings' if kind == 'holdings' else 'watchlist'}_{market_key}.csv"
    return _repo_root() / filename


def _normalize_edit_symbol(symbol: Any, market: str) -> str:
    value = _symbol_value(symbol)
    market_key = _market_norm(market)
    if market_key == "kr":
        digits = re.sub(r"\D", "", value)
        return digits.zfill(6)[-6:] if digits else ""
    return value.upper()


def _read_edit_rows(kind: str, market: str = "all") -> list[dict[str, Any]]:
    markets = ["kr", "us"] if _market_norm(market) == "all" else [_market_norm(market)]
    names = _build_name_map()
    rows: list[dict[str, Any]] = []
    for mk in markets:
        path = _editable_csv_path(kind, mk)
        for row in _read_csv(path, 20000):
            symbol = _normalize_edit_symbol(_symbol(row, mk), mk)
            if not symbol:
                continue
            name = _display_name(row, symbol, mk, names)
            item: dict[str, Any] = {
                "market": mk,
                "symbol": symbol,
                "name": name,
                "source": path.name,
                "sourcePath": str(path),
            }
            if kind == "holdings":
                item["quantity"] = _num(_text(row, ["quantity", "qty", "?섎웾"], ""), 0)
                item["avgPrice"] = _num(_text(row, ["avgPrice", "avg_price", "averagePrice", "?됯퇏?④?", "留ㅼ엯媛"], ""), 0)
            rows.append(item)
    rows.sort(key=lambda x: (str(x.get("market", "")), str(x.get("symbol", ""))))
    return rows


def _backup_file(path: Path) -> Path | None:
    if not path.exists():
        return None
    backup_dir = _repo_root() / "_archive_old_files" / "mone_edit_backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp_value = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = backup_dir / f"{path.name}.bak_{stamp_value}"
    backup.write_bytes(path.read_bytes())
    return backup


_CSV_WRITE_LOCK = threading.Lock()


def _write_csv_rows(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    # 동시 쓰기(여러 요청/스케줄러가 같은 CSV를 동시에 rewrite)가 파일 바이트를 뒤섞는
    # torn-write 손상을 막기 위해, 임시 파일에 전체를 쓴 뒤 os.replace로 원자적 치환한다.
    path.parent.mkdir(parents=True, exist_ok=True)
    with _CSV_WRITE_LOCK:
        tmp_path = path.with_name(f".{path.name}.tmp{os.getpid()}_{threading.get_ident()}")
        with tmp_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow({key: row.get(key, "") for key in fieldnames})
        os.replace(tmp_path, path)


def _collection_target_path(market: str) -> Path:
    return _repo_root() / "data" / "stockapp" / f"kis_collection_targets_{market}.csv"


def _append_collection_targets(rows: list[dict[str, Any]], default_reason: str) -> dict[str, Any]:
    updated_files: list[str] = []
    updated_count = 0
    by_market: dict[str, list[dict[str, Any]]] = {"kr": [], "us": []}
    for row in rows:
        market = _market_norm(row.get("market", "kr"))
        if market not in {"kr", "us"}:
            continue
        symbol = _normalize_edit_symbol(row.get("symbol", ""), market)
        if not symbol:
            continue
        by_market[market].append({
            "market": market,
            "symbol": symbol,
            "name": str(row.get("name") or _fallback_name(symbol, market)).strip(),
            "reason": str(row.get("targetReason") or row.get("_targetReason") or default_reason).strip() or default_reason,
            "updatedAt": datetime.now().isoformat(timespec="seconds"),
        })

    for market, new_rows in by_market.items():
        if not new_rows:
            continue
        path = _collection_target_path(market)
        existing: dict[str, dict[str, Any]] = {}
        for row in _read_csv(path, 20000):
            symbol = _normalize_edit_symbol(_text(row, ["symbol", "code", "ticker"], ""), market)
            if not symbol:
                continue
            existing[symbol] = {
                "market": market,
                "symbol": symbol,
                "name": _text(row, ["name", "companyName"], _fallback_name(symbol, market)),
                "reason": _text(row, ["reason"], "existing"),
                "updatedAt": _text(row, ["updatedAt"], ""),
            }
        before = len(existing)
        for row in new_rows:
            existing[row["symbol"]] = row
        _write_csv_rows(
            path,
            ["market", "symbol", "name", "reason", "updatedAt"],
            sorted(existing.values(), key=lambda item: item["symbol"]),
        )
        updated_count += max(0, len(existing) - before) + len(new_rows)
        updated_files.append(str(path))

    return {"targetCount": updated_count, "targetFiles": updated_files}


def _horizon_window_days(horizon: str) -> int:
    # mid 전략까지 커버하기 위해 mid는 D+21로 확장 (기존: short=3, swing=5, mid=20)
    return {"short": 5, "swing": 10, "mid": 21, "long": 21}.get(str(horizon or "swing"), 10)


def _date_add_days(date_text: str, days: int) -> str:
    try:
        base = datetime.fromisoformat(str(date_text)[:10])
    except Exception:
        base = datetime.now()
    return (base + timedelta(days=days)).date().isoformat()


def _date_add_trading_days(date_text: str, days: int) -> str:
    try:
        current = datetime.fromisoformat(str(date_text)[:10])
    except Exception:
        current = datetime.now()
    remaining = max(0, int(days or 0))
    while remaining > 0:
        current = current + timedelta(days=1)
        if current.weekday() < 5:
            remaining -= 1
    return current.date().isoformat()


def _ledger_path() -> Path:
    return _repo_root() / "reports" / "virtual_prediction_ledger.csv"


def _validation_path() -> Path:
    return _repo_root() / "reports" / "virtual_validation_results.csv"


def _normalize_ledger_due_dates(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    changed = False
    for row in rows:
        created = str(row.get("createdAt") or "")[:10]
        if not created:
            continue
        window = int(_num(row.get("validationWindowDays")) or _horizon_window_days(str(row.get("horizon") or "swing")))
        due = _date_add_trading_days(created, window)
        if str(row.get("validationDueDate") or "") != due:
            row["validationWindowDays"] = window
            row["validationDueDate"] = due
            changed = True
    if changed:
        _write_csv_rows(_ledger_path(), [
            "predictionId", "createdAt", "market", "symbol", "name", "mode", "horizon",
            "entryPrice", "stopPrice", "targetPrice", "expectedPrice", "probability",
            "validationWindowDays", "validationDueDate", "status", "source",
        ], rows)
    return rows


def _prediction_id(item: dict[str, Any], created_date: str) -> str:
    return "|".join([
        str(item.get("market") or ""),
        str(item.get("symbol") or ""),
        str(item.get("mode") or ""),
        str(item.get("horizon") or ""),
        created_date,
    ])


def _is_valid_market_symbol(market: str, symbol: Any) -> bool:
    text = str(symbol or "").strip().upper()
    if str(market or "").lower() == "kr":
        return bool(re.fullmatch(r"\d{6}", re.sub(r"\D", "", text)))
    if text in {"", "NAN", "NA", "NONE", "NULL"}:
        return False
    return bool(re.fullmatch(r"[A-Z][A-Z0-9.-]{0,9}", text))


def _record_virtual_ledger(items: list[dict[str, Any]], source: str = "recommendations") -> list[str]:
    if not items:
        return []
    path = _ledger_path()
    existing = _read_csv(path, 100000)
    keyed = {str(row.get("predictionId") or ""): row for row in existing if row.get("predictionId")}
    today = datetime.now().date().isoformat()
    prediction_ids: set[str] = set()
    for item in items:
        market = str(item.get("market") or "").lower()
        symbol = str(item.get("symbol") or "").strip().upper()
        if not _is_valid_market_symbol(market, symbol):
            continue
        entry = _num(item.get("entry"))
        stop = _num(item.get("stop"))
        target = _num(item.get("target"))
        if entry <= 0 or stop <= 0 or target <= 0:
            continue
        horizon = str(item.get("horizon") or "swing")
        window = _horizon_window_days(horizon)
        ledger_item = {**item, "market": market, "symbol": symbol}
        prediction_id = _prediction_id(ledger_item, today)
        prediction_ids.add(prediction_id)
        record = keyed.setdefault(prediction_id, {
            "predictionId": prediction_id,
            "createdAt": today,
            "market": market,
            "symbol": symbol,
            "name": item.get("name", ""),
            "mode": item.get("mode", ""),
            "horizon": horizon,
            "entryPrice": entry,
            "stopPrice": stop,
            "targetPrice": target,
            "expectedPrice": _num(item.get("expectedPrice")),
            "probability": _num(item.get("probability")),
            # 랭킹이 실제로 쓰는 점수와 국면을 같이 남긴다.
            # 이게 없으면 "점수 상위 구간이 정말 더 나은가", "약세장이 얼마나
            # 갉아먹는가"를 **라이브 표본으로는 검증할 방법이 없다** — 지금까지
            # 그 판정을 walk-forward(낙관 편향)에만 의존해 온 이유가 이것이다.
            # 앙상블 82,251건에서 점수 70-100 구간(전체의 36%)이 60-65보다
            # 나빴는데, 서빙은 finalScore 내림차순으로 고른다.
            "finalScore": _num(item.get("finalScore")),
            "regime": str(item.get("regime") or item.get("marketRegime") or ""),
            "validationWindowDays": window,
            "validationDueDate": _date_add_trading_days(today, window),
            "status": "PENDING",
            "source": source,
        })
        record["validationWindowDays"] = window
        record["validationDueDate"] = _date_add_trading_days(str(record.get("createdAt") or today), window)
    if not prediction_ids:
        return []
    _write_csv_rows(path, [
        "predictionId", "createdAt", "market", "symbol", "name", "mode", "horizon",
        "entryPrice", "stopPrice", "targetPrice", "expectedPrice", "probability",
        "finalScore", "regime",
        "validationWindowDays", "validationDueDate", "status", "source",
    ], list(keyed.values()))
    return sorted(prediction_ids)


def _ohlcv_rows_for(market: str, symbol: str) -> list[dict[str, Any]]:
    if not _is_valid_market_symbol(market, symbol):
        return []
    paths = [
        _repo_root() / "data" / "market" / "ohlcv" / f"{market}_{symbol}_daily.csv",
        _repo_root() / "data" / "stockapp" / f"{market}_{symbol}_daily.csv",
        _repo_root() / "reports" / f"{market}_{symbol}_daily.csv",
    ]
    for path in paths:
        rows = _read_csv(path, 100000)
        if rows:
            rows.sort(key=lambda row: _text(row, ["date", "Date", "날짜"], ""))
            return rows
    return []


_V65_HORIZON_VALIDATION_DAYS = {"short": 5, "swing": 10, "mid": 21}


def _v65_window_cutoff(horizon: str, due: str) -> str:
    """scripts/settle_pending_validations.py와 같은 horizon별 여유 창을 쓴다.

    예전엔 정확히 validationDueDate까지만 보고 그 이후 체결은 무시했는데, 정산
    스크립트는 D+(horizon별 5~21일)+7일까지 기다려준다. 창 길이가 서로 다르면
    같은 예측을 두 엔진이 다른 결과로 판정할 수 있어 맞춰준다.
    """
    extra_days = _V65_HORIZON_VALIDATION_DAYS.get(str(horizon or "swing").lower(), 10) + 7
    try:
        base = datetime.fromisoformat(str(due)[:10])
    except Exception:
        return due
    return (base + timedelta(days=extra_days)).date().isoformat()


def _validate_virtual_ledger() -> dict[str, Any]:
    ledger = _normalize_ledger_due_dates(_read_csv(_ledger_path(), 100000))
    today = datetime.now().date().isoformat()
    results: list[dict[str, Any]] = []
    wins = 0
    executed = 0
    not_executed_count = 0
    data_pending_count = 0
    for row in ledger:
        due = str(row.get("validationDueDate") or "")
        status = "PENDING" if due > today else "VALIDATABLE"
        market = str(row.get("market") or "kr").lower()
        symbol = str(row.get("symbol") or "")
        horizon = str(row.get("horizon") or "swing").lower()
        entry = _num(row.get("entryPrice"))
        stop = _num(row.get("stopPrice"))
        target = _num(row.get("targetPrice"))
        created = str(row.get("createdAt") or "")
        window_cutoff = _v65_window_cutoff(horizon, due)
        window_rows = [r for r in _ohlcv_rows_for(market, symbol) if created < _text(r, ["date", "Date", "날짜"], "") <= window_cutoff]
        result = {
            **row,
            "isExecuted": "false",
            "targetHit": "false",
            "stopHit": "false",
            "exitPrice": "",
            "returnPct": "",
            "result": status,
            "reason": "검증 대기" if status == "PENDING" else "",
            "dataStatus": "NORMAL",
        }
        if status != "PENDING":
            if not _is_valid_market_symbol(market, symbol) and str(row.get("predictionId") or "").count("|") >= 4:
                result.update({
                    "result": "INVALID_SYMBOL",
                    "reason": "invalid symbol",
                    "dataStatus": "INVALID_SYMBOL",
                    "exitStatus": "INVALID_SYMBOL",
                })
                results.append(result)
                continue
            if not window_rows:
                data_pending_count += 1
                result.update({"result": "DATA_PENDING", "reason": "검증 기간 OHLCV 없음", "dataStatus": "DATA_PENDING"})
            else:
                # ── 선착순 청산 ────────────────────────────────────────
                # 예전엔 창 **전체**를 훑어 target_hit/stop_hit 플래그를 모은 뒤
                # 마지막에 한 번 판정했다. 그러면 2일차에 목표를 찍고 9일차에
                # 손절을 찍은 거래가 STOP_FIRST(손실)로 기록된다 — 실제로는
                # 2일차에 익절되어 포지션이 이미 없는데도.
                #
                # 2026-07-29 실측: STOP_FIRST로 기록된 110건 중 **46건(41.8%)이
                # 목표 먼저**였다. 이 편향을 바로잡으면 정산 663건의 평균손익이
                # -5.015% -> -3.826%(+1.189%p), 승률 15.4% -> 22.3%로 바뀐다.
                # 즉 기록이 체계적으로 **비관** 쪽이었다.
                #
                # 같은 날 둘 다 닿은 경우만 보수적으로 손절 우선을 유지한다
                # (일봉으로는 순서를 알 수 없으므로).
                touched = False
                target_hit = False
                stop_hit = False
                exited = False
                close_price = 0.0
                for bar in window_rows:
                    high = _num(_text(bar, ["high", "High", "고가"], ""))
                    low = _num(_text(bar, ["low", "Low", "저가"], ""))
                    bar_close = _num(_text(bar, ["close", "Close", "종가"], ""))
                    if bar_close:
                        # 청산 후의 종가는 더 이상 이 거래와 무관하다.
                        if not exited:
                            close_price = bar_close
                    if not touched:
                        if not (low <= entry <= high):
                            continue
                        touched = True
                    if exited:
                        continue
                    day_target = high >= target
                    day_stop = low <= stop
                    if day_target and day_stop:
                        # 둘 다 세워야 아래 판정에서 STOP_FIRST가 된다. 이제
                        # STOP_FIRST는 **같은 날 동시 도달**만 뜻한다(원래 의도).
                        target_hit = True
                        stop_hit = True
                        exited = True
                    elif day_target:
                        target_hit = True
                        exited = True
                    elif day_stop:
                        stop_hit = True
                        exited = True
                if not touched:
                    not_executed_count += 1
                    result.update({"result": "NOT_EXECUTED", "reason": "진입가 미도달"})
                else:
                    executed += 1
                    if stop_hit and target_hit:
                        exit_price = stop
                        result_name = "STOP_FIRST"
                        reason = "목표/손절 동시 터치, 보수적 손절 우선"
                    elif stop_hit:
                        exit_price = stop
                        result_name = "STOP"
                        reason = "손절가 도달"
                    elif target_hit:
                        exit_price = target
                        result_name = "TARGET"
                        reason = "목표가 도달"
                        wins += 1
                    else:
                        exit_price = close_price
                        result_name = "HOLDING_EVAL"
                        reason = "목표/손절 미도달, 종가 평가"
                    return_pct = (exit_price - entry) / entry * 100 if entry > 0 else 0
                    result.update({
                        "isExecuted": "true",
                        "targetHit": "true" if target_hit else "false",
                        "stopHit": "true" if stop_hit else "false",
                        "exitPrice": exit_price,
                        "returnPct": round(return_pct, 4),
                        "result": result_name,
                        "reason": reason,
                        "validationRule": "entry_touch_only",
                    })
        results.append(result)
    _write_csv_rows(_validation_path(), [
        "predictionId", "createdAt", "market", "symbol", "name", "mode", "horizon",
        "entryPrice", "stopPrice", "targetPrice", "expectedPrice", "probability",
        "finalScore", "regime",
        "validationWindowDays", "validationDueDate", "status", "source", "isExecuted",
        "targetHit", "stopHit", "exitPrice", "returnPct", "result", "reason", "dataStatus", "validationRule",
    ], results)
    pending_count = sum(1 for row in results if row.get("result") == "PENDING")
    evaluable_count = len([row for row in results if row.get("dataStatus") != "DATA_PENDING" and row.get("result") != "PENDING"])
    return {
        "status": "OK",
        "count": len(results),
        "pendingCount": pending_count,
        "executedCount": executed,
        "notExecutedCount": not_executed_count,
        "dataPendingCount": data_pending_count,
        "executionRate": round(executed / max(1, evaluable_count) * 100, 2) if results else 0.0,
        "winRate": round(wins / executed * 100, 2) if executed else 0.0,
        "validationPolicy": _validation_policy_payload(),
        "items": results,
    }


def _quote_map(*args, **kwargs):
    return {}

def _clear_mone_edit_caches() -> None:
    for fn in [
        _build_name_map,
        _watch_symbols,
        _all_symbol_rows,
        _quote_index,
        _symbols_payload_cached,
        _symbols_payload,
        _quote_map,
    ]:
        try:
            fn.cache_clear()  # type: ignore[attr-defined]
        except Exception:
            pass


def _save_edit_rows(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    raw_items = payload.get("items") if isinstance(payload, dict) else []
    if not isinstance(raw_items, list):
        return {"status": "ERROR", "error": "items must be a list", "items": [], "count": 0}

    grouped: dict[str, list[dict[str, Any]]] = {"kr": [], "us": []}
    errors: list[str] = []

    for idx, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            continue
        market = _market_norm(raw.get("market", "kr"))
        if market not in {"kr", "us"}:
            market = _infer_market(str(raw.get("symbol", "")), market)
        symbol = _normalize_edit_symbol(raw.get("symbol", ""), market)
        name = str(raw.get("name") or _fallback_name(symbol, market)).strip()
        if not symbol:
            errors.append(f"{idx + 1} row symbol missing")
            continue
        if market == "kr" and not re.fullmatch(r"\d{6}", symbol):
            errors.append(f"{idx + 1} row KR symbol must be 6 digits")
            continue

        if kind == "holdings":
            qty = _num(raw.get("quantity"), 0)
            avg = _num(raw.get("avgPrice"), 0)
            if qty <= 0:
                errors.append(f"{symbol} quantity must be greater than 0")
                continue
            if avg <= 0:
                errors.append(f"{symbol} avgPrice must be greater than 0")
                continue
            grouped[market].append({
                "symbol": symbol,
                "name": name,
                "market": market,
                "quantity": qty,
                "avgPrice": avg,
                "_targetReason": str(raw.get("targetReason") or "holding_added").strip(),
            })
        else:
            grouped[market].append({
                "symbol": symbol,
                "name": name,
                "market": market,
                "_targetReason": str(raw.get("targetReason") or "user_added").strip(),
            })

    if errors:
        return {"status": "ERROR", "error": "; ".join(errors[:5]), "items": [], "count": 0}

    backups: list[str] = []
    for market, rows in grouped.items():
        path = _editable_csv_path(kind, market)
        backup = _backup_file(path)
        if backup:
            backups.append(str(backup))
        if kind == "holdings":
            _write_csv_rows(path, ["symbol", "name", "market", "quantity", "avgPrice"], rows)
        else:
            _write_csv_rows(path, ["symbol", "name", "market"], rows)

    target_info = _append_collection_targets(
        [row for rows in grouped.values() for row in rows],
        "holding_added" if kind == "holdings" else "user_added",
    )

    _clear_mone_edit_caches()
    merged = _read_edit_rows(kind, "all")
    return {
        "status": "OK",
        "kind": kind,
        "count": len(merged),
        "items": merged,
        "backupCount": len(backups),
        "backups": backups,
        **target_info,
        "updatedAt": datetime.now().isoformat(),
    }



_JOURNAL_PATH = None

def _journal_path() -> Path:
    global _JOURNAL_PATH
    if _JOURNAL_PATH is None:
        _JOURNAL_PATH = _repo_root() / "reports" / "trading_journal.json"
    return _JOURNAL_PATH

def _load_journal() -> list[dict[str, Any]]:
    p = _journal_path()
    if not p.exists():
        return []
    try:
        import json as _json
        return _json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []

def _save_journal(entries: list[dict[str, Any]]) -> None:
    import json as _json
    p = _journal_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")

def _journal_payload(market: str) -> dict[str, Any]:
    entries = _load_journal()
    if market != "all":
        entries = [e for e in entries if str(e.get("market") or "kr").lower() == market]
    entries.sort(key=lambda e: str(e.get("createdAt") or ""), reverse=True)
    return {"status": "OK", "market": market, "count": len(entries), "items": entries[:100]}

def _journal_add_payload(data: dict[str, Any]) -> dict[str, Any]:
    import uuid as _uuid
    entries = _load_journal()
    entry = {
        "id":         str(_uuid.uuid4())[:8],
        "createdAt":  datetime.now().isoformat(timespec="seconds"),
        "market":     str(data.get("market") or "kr").lower(),
        "symbol":     str(data.get("symbol") or ""),
        "name":       str(data.get("name") or ""),
        "action":     str(data.get("action") or "BUY"),   # BUY / SELL / NOTE
        "price":      _num(data.get("price")),
        "qty":        _num(data.get("qty")),
        "memo":       str(data.get("memo") or "")[:100],  # 100자 제한
        "review":     str(data.get("review") or ""),      # 청산 후 복기
        "result":     str(data.get("result") or ""),      # WIN / LOSS / BREAK_EVEN
        "returnPct":  _num(data.get("returnPct")),
        "tags":       data.get("tags") or [],
    }
    entries.insert(0, entry)
    _save_journal(entries)
    return {"status": "OK", "entry": entry}

def _journal_update_payload(entry_id: str, data: dict[str, Any]) -> dict[str, Any]:
    entries = _load_journal()
    for e in entries:
        if e.get("id") == entry_id:
            for k in ("memo", "review", "result", "returnPct", "tags"):
                if k in data:
                    e[k] = data[k]
            e["updatedAt"] = datetime.now().isoformat(timespec="seconds")
            _save_journal(entries)
            return {"status": "OK", "entry": e}
    return {"status": "NOT_FOUND"}

def _journal_delete_payload(entry_id: str) -> dict[str, Any]:
    entries = _load_journal()
    before = len(entries)
    entries = [e for e in entries if e.get("id") != entry_id]
    _save_journal(entries)
    return {"status": "OK", "deleted": before - len(entries)}


def _benchmark_comparison_payload(market: str) -> dict[str, Any]:
    """보유종목 포트폴리오 수익률 vs 지수 수익률 비교."""
    if _market_norm(market) == "all":
        # 전체 뷰: 국장은 KOSPI, 미장은 S&P500 대비로 각각 계산해 합친다.
        merged_items: list[dict[str, Any]] = []
        parts: list[str] = []
        total_cost = total_value = 0.0
        for mk, label in (("kr", "KOSPI"), ("us", "S&P500")):
            sub = _benchmark_comparison_payload(mk)
            if sub.get("status") != "OK":
                continue
            parts.append(label)
            for it in sub.get("items", []):
                merged_items.append({**it, "benchmarkName": label})
                total_cost += _num(it.get("cost"))
                total_value += _num(it.get("value"))
        if not merged_items:
            return {"status": "NO_DATA", "market": "all",
                    "reason": "보유종목 또는 벤치마크 데이터 없음"}
        total_pnl_pct = (total_value - total_cost) / total_cost * 100.0 if total_cost else 0.0
        beating = sum(1 for i in merged_items if (i.get("alpha") or 0) > 0)
        return {
            "status": "OK",
            "market": "all",
            "benchmark": " · ".join(parts) or "KOSPI · S&P500",
            "mixedBenchmark": True,
            "benchmarkLatestDate": "",
            "totalPortfolioReturn": round(total_pnl_pct, 2),
            "beatingBenchmark": beating,
            "totalItems": len(merged_items),
            "items": sorted(merged_items, key=lambda x: (x.get("alpha") or -999), reverse=True),
        }
    market = _market_norm(market)
    repo   = _repo_root()

    # 벤치마크 지수 파일
    bm_sym   = "KOSPI" if market == "kr" else "SP500"
    bm_path  = repo / "data" / "market" / "ohlcv" / f"{market}_{bm_sym}_daily.csv"
    bm_rows  = _read_csv(bm_path, 5000)
    bm_index: dict[str, float] = {}
    for r in bm_rows:
        d = _text(r, ["date", "Date"])
        c = _num(_text(r, ["close", "Close", "종가"]))
        if d and c:
            bm_index[d] = c

    # 보유종목 로드
    holdings_data: list[dict[str, Any]] = []
    try:
        from app.engine.mone_v802_holdings_clean import holdings_clean_payload
        h = holdings_clean_payload(market=market, limit=200)
        holdings_data = h.get("items", [])
    except Exception:
        pass

    if not holdings_data or not bm_index:
        return {"status": "NO_DATA", "market": market,
                "reason": "보유종목 또는 벤치마크 데이터 없음"}

    bm_dates = sorted(bm_index.keys())
    bm_latest_date  = bm_dates[-1] if bm_dates else None
    bm_latest_close = bm_index.get(bm_latest_date, 0) if bm_latest_date else 0

    items: list[dict[str, Any]] = []
    total_cost = total_value = 0.0

    for h in holdings_data:
        sym       = str(h.get("symbol") or "").strip()
        avg_price = _num(h.get("avgPrice") or h.get("avg_price") or 0) or 0
        qty       = _num(h.get("quantity") or h.get("qty") or 0) or 0
        cur_price = _num(h.get("currentPrice") or h.get("current_price") or 0) or 0
        if avg_price <= 0 or qty <= 0:
            continue

        cost  = avg_price * qty
        value = (cur_price if cur_price > 0 else avg_price) * qty
        pnl_pct = (value - cost) / cost * 100.0 if cost > 0 else 0.0

        # 보유 시작일 추정: OHLCV에서 avgPrice 근처 날짜 찾기
        ohlcv_path = repo / "data" / "market" / "ohlcv" / f"{market}_{sym}_daily.csv"
        entry_date: str | None = None
        if ohlcv_path.exists():
            ohlcv_rows = _read_csv(ohlcv_path, 5000)
            # avgPrice에 가장 가까운 날짜를 진입일로 추정
            best_diff = float("inf")
            for row in ohlcv_rows:
                c = _num(_text(row, ["close", "Close", "종가"]))
                d = _text(row, ["date", "Date"])
                if c and d:
                    diff = abs(c - avg_price) / avg_price
                    if diff < best_diff:
                        best_diff = diff
                        entry_date = d

        # 벤치마크 진입일 가격
        bm_entry = None
        if entry_date and bm_index:
            # entry_date 이후 가장 가까운 벤치마크 날짜
            for d in sorted(bm_index.keys()):
                if d >= entry_date:
                    bm_entry = bm_index[d]
                    break

        bm_pct: float | None = None
        if bm_entry and bm_latest_close:
            bm_pct = (bm_latest_close - bm_entry) / bm_entry * 100.0

        alpha: float | None = round(pnl_pct - bm_pct, 2) if bm_pct is not None else None
        items.append({
            "symbol":    sym,
            "name":      str(h.get("name") or sym),
            "entryDate": entry_date,
            "portfolioReturn": round(pnl_pct, 2),
            "benchmarkReturn": round(bm_pct, 2) if bm_pct is not None else None,
            "alpha":     alpha,
            "cost":      round(cost, 0),
            "value":     round(value, 0),
        })
        total_cost  += cost
        total_value += value

    total_pnl_pct  = (total_value - total_cost) / total_cost * 100.0 if total_cost else 0.0
    beating_count  = sum(1 for i in items if (i["alpha"] or 0) > 0)

    return {
        "status": "OK",
        "market": market,
        "benchmark": bm_sym,
        "benchmarkLatestDate": bm_latest_date,
        "totalPortfolioReturn": round(total_pnl_pct, 2),
        "beatingBenchmark": beating_count,
        "totalItems": len(items),
        "items": sorted(items, key=lambda x: (x["alpha"] or -999), reverse=True),
    }


def _index_chart_payload(index_symbol: str, market: str = "kr", limit: int = 260) -> dict[str, Any]:
    market = _market_norm(market)
    symbol = str(index_symbol or "").strip().upper()
    if not symbol:
        return {"status": "NO_SYMBOL", "market": market, "symbol": "", "items": [], "count": 0}

    symbol_alias = {
        "KS11": "KOSPI",
        "^KS11": "KOSPI",
        "KQ11": "KOSDAQ",
        "^KQ11": "KOSDAQ",
        "GSPC": "SP500",
        "^GSPC": "SP500",
        "S&P500": "SP500",
        "SNP500": "SP500",
    }
    symbol = symbol_alias.get(symbol, symbol)

    repo = _repo_root()
    path = repo / "data" / "market" / "ohlcv" / f"{market}_{symbol}_daily.csv"
    if not path.exists() and market == "us" and symbol == "SP500":
        path = repo / "data" / "market" / "ohlcv" / "us_SPY_daily.csv"
        symbol = "SPY"

    rows: list[dict[str, Any]] = []
    for row in _read_csv(path, 10000):
        date = _text(row, ["date", "Date", "날짜"])
        close = _num(_text(row, ["close", "Close", "종가"]))
        if not date or close <= 0:
            continue
        rows.append({
            "date": date,
            "open": _num(_text(row, ["open", "Open", "시가"]), close),
            "high": _num(_text(row, ["high", "High", "고가"]), close),
            "low": _num(_text(row, ["low", "Low", "저가"]), close),
            "close": close,
            "volume": _num(_text(row, ["volume", "Volume", "거래량"]), 0),
            "source": _text(row, ["source", "_source_path"], path.name),
        })

    rows = sorted(rows, key=lambda r: r["date"])
    if limit and limit > 0:
        rows = rows[-min(limit, 2000):]

    status = "OK" if rows else "NO_DATA"
    return {
        "status": status,
        "market": market,
        "symbol": symbol,
        "source": _safe_rel(path),
        "count": len(rows),
        "latestDate": rows[-1]["date"] if rows else None,
        "items": rows,
    }


def _portfolio_nav_payload(limit: int = 120) -> dict[str, Any]:
    repo = _repo_root()
    path = repo / "data" / "portfolio" / "portfolio_daily_nav.csv"
    rows: list[dict[str, Any]] = []
    for row in _read_csv(path, 5000):
        date = _text(row, ["date", "Date", "날짜"])
        total = _num(_text(row, ["total_value", "totalValue", "nav"]))
        if not date or total <= 0:
            continue
        rows.append({
            "date": date,
            "updatedAt": _text(row, ["updated_at", "updatedAt"]),
            "totalValue": total,
            "cash": _num(_text(row, ["cash"]), 0),
            "holdingsValue": _num(_text(row, ["holdings_value", "holdingsValue"]), total),
            "dailyReturn": _num(_text(row, ["daily_return", "dailyReturn"]), 0),
            "cumulativeReturn": _num(_text(row, ["cumulative_return", "cumulativeReturn"]), 0),
            "krValue": _num(_text(row, ["kr_value", "krValue"]), 0),
            "usValue": _num(_text(row, ["us_value", "usValue"]), 0),
            "maxDrawdownPct": _num(_text(row, ["max_drawdown_pct", "maxDrawdownPct"]), 0),
            "positionCount": int(_num(_text(row, ["position_count", "positionCount"]), 0)),
            "benchmarkReturn": _num(_text(row, ["benchmark_return", "benchmarkReturn", "kospi_return"]), 0),
            "isBackfill": str(_text(row, ["is_backfill", "isBackfill"], "")).lower() in {"1", "true", "yes"},
        })

    rows = sorted(rows, key=lambda r: r["date"])
    if limit and limit > 0:
        rows = rows[-min(limit, 1000):]

    return {
        "status": "OK" if rows else "NO_DATA",
        "source": _safe_rel(path),
        "count": len(rows),
        "latestDate": rows[-1]["date"] if rows else None,
        "items": rows,
    }


def _correlation_payload(market: str, days: int = 60) -> dict[str, Any]:
    """보유종목 간 일별 수익률 상관계수 매트릭스."""
    market = _market_norm(market)
    repo   = _repo_root()

    holdings_data: list[dict[str, Any]] = []
    try:
        from app.engine.mone_v802_holdings_clean import holdings_clean_payload
        h = holdings_clean_payload(market=market, limit=200)
        holdings_data = h.get("items", [])
    except Exception:
        pass

    symbols = [str(h.get("symbol") or "").strip() for h in holdings_data if h.get("symbol")]
    names   = {str(h.get("symbol") or "").strip(): str(h.get("name") or "") for h in holdings_data}
    # 종목별 실제 시장(전체 뷰에서 KR/US 혼합 시 OHLCV 경로 접두사를 종목 시장으로 잡는다).
    sym_market = {
        str(h.get("symbol") or "").strip(): ("us" if str(h.get("market") or market).lower() == "us" else "kr")
        for h in holdings_data if h.get("symbol")
    }

    if len(symbols) < 2:
        return {"status": "NO_DATA", "market": market, "reason": "보유종목 2개 이상 필요"}

    # 각 종목 최근 N일 종가 로드
    close_series: dict[str, list[float]] = {}
    date_series:  dict[str, list[str]]   = {}

    for sym in symbols:
        mk = sym_market.get(sym) or (market if market in ("kr", "us") else "kr")
        path = repo / "data" / "market" / "ohlcv" / f"{mk}_{sym}_daily.csv"
        rows = _read_csv(path, 5000)
        closes = []
        dates  = []
        for r in sorted(rows, key=lambda x: _text(x, ["date", "Date"]))[-days:]:
            c = _num(_text(r, ["close", "Close", "종가"]))
            d = _text(r, ["date", "Date"])
            if c and d:
                closes.append(c)
                dates.append(d)
        if len(closes) >= 10:
            close_series[sym] = closes
            date_series[sym]  = dates

    valid_syms = list(close_series.keys())
    if len(valid_syms) < 2:
        return {"status": "NO_DATA", "market": market, "reason": "OHLCV 데이터 부족"}

    # 일별 수익률
    def returns(prices: list[float]) -> list[float]:
        return [(prices[i] - prices[i-1]) / prices[i-1] for i in range(1, len(prices))]

    ret_series = {sym: returns(close_series[sym]) for sym in valid_syms}

    # 상관계수 계산
    def pearson(a: list[float], b: list[float]) -> float | None:
        n = min(len(a), len(b))
        if n < 5:
            return None
        a, b = a[-n:], b[-n:]
        ma = sum(a) / n
        mb = sum(b) / n
        num   = sum((a[i]-ma)*(b[i]-mb) for i in range(n))
        denom = (sum((x-ma)**2 for x in a) * sum((x-mb)**2 for x in b)) ** 0.5
        return round(num / denom, 3) if denom > 1e-10 else None

    matrix: list[dict[str, Any]] = []
    for i, sym_i in enumerate(valid_syms):
        for j, sym_j in enumerate(valid_syms):
            if i >= j:
                continue
            r = pearson(ret_series[sym_i], ret_series[sym_j])
            if r is not None:
                matrix.append({
                    "sym1": sym_i, "name1": names.get(sym_i, sym_i),
                    "sym2": sym_j, "name2": names.get(sym_j, sym_j),
                    "corr": r,
                    "level": "높음" if abs(r) >= 0.7 else "중간" if abs(r) >= 0.4 else "낮음",
                })

    high_corr = [m for m in matrix if m["corr"] >= 0.7]
    matrix.sort(key=lambda x: -abs(x["corr"]))

    return {
        "status": "OK",
        "market": market,
        "days": days,
        "symbols": valid_syms,
        "names": names,
        "matrix": matrix[:30],
        "highCorrelationPairs": high_corr,
        "warning": len(high_corr) > 0,
    }


def _sector_exposure_payload(market: str) -> dict[str, Any]:
    """보유종목 기준 섹터 노출도 + 최대 동시 손실 시뮬레이션."""
    market = _market_norm(market)
    repo   = _repo_root()

    # sector_map 로드
    sector_map = _sector_lookup(market)

    # 보유종목 로드
    holdings: list[dict[str, Any]] = []
    try:
        from app.engine.mone_v802_holdings_clean import holdings_clean_payload
        h = holdings_clean_payload(market=market, limit=200)
        holdings = h.get("items", [])
    except Exception:
        pass

    if not holdings:
        return {"status": "NO_DATA", "market": market, "sectors": [], "maxLossSimulation": None}

    # 종목별 평가금액
    total_value = 0.0
    items_with_val: list[dict[str, Any]] = []
    for h in holdings:
        qty       = _num(h.get("quantity") or h.get("qty") or 0)
        cur_price = _num(h.get("currentPrice") or h.get("current_price") or 0)
        avg_price = _num(h.get("avgPrice") or h.get("avg_price") or 0)
        val       = qty * (cur_price if cur_price > 0 else avg_price)
        stop_price = _num(h.get("stopPrice") or 0)
        # 종목 시장별로 심볼을 정규화한다. KR은 6자리 0패딩, US는 대문자 티커 그대로.
        # (기존엔 US 티커에도 zfill(6)을 걸어 'NFLX'→'00NFLX'가 되어 sector_map_us와
        #  매칭 실패 → US 섹터가 전부 'Other'로 나오던 버그.)
        item_mkt = "us" if str(h.get("market") or market).lower() == "us" else "kr"
        raw_sym = str(h.get("symbol") or "").strip()
        sym = raw_sym.upper() if item_mkt == "us" else raw_sym.lstrip("0").zfill(6)
        # 보유에 손절가가 없으면(브로커 동기화는 손절가 미제공) ATR로 추산해 손절 시뮬레이션이 비지 않게 한다.
        if stop_price <= 0 and cur_price > 0:
            try:
                from app.engine.mone_v77_holdings_risk import derive_fallback_stop
                stop_price = derive_fallback_stop(item_mkt, sym, cur_price)
            except Exception:
                pass
        sector = sector_map.get(sym) or str(h.get("sector") or h.get("sectorLabel") or "Other")
        items_with_val.append({
            "symbol":  sym,
            "name":    str(h.get("name") or sym),
            "sector":  sector,
            "value":   val,
            "qty":     qty,
            "avgPrice": avg_price,
            "currentPrice": cur_price if cur_price > 0 else avg_price,
            "stopPrice": stop_price,
        })
        total_value += val

    # 섹터별 집계
    sector_totals: dict[str, float] = {}
    sector_items:  dict[str, list]  = {}
    for it in items_with_val:
        sec = it["sector"]
        sector_totals[sec] = sector_totals.get(sec, 0) + it["value"]
        sector_items.setdefault(sec, []).append(it["name"])

    sectors = sorted([
        {
            "sector":  sec,
            "value":   round(val, 0),
            "pct":     round(val / total_value * 100, 1) if total_value else 0,
            "symbols": sector_items.get(sec, []),
        }
        for sec, val in sector_totals.items()
    ], key=lambda x: -x["pct"])

    # 최대 동시 손실 시뮬레이션 (전부 손절가 터치)
    max_loss = 0.0
    max_loss_items: list[dict[str, Any]] = []
    for it in items_with_val:
        if it["stopPrice"] > 0 and it["currentPrice"] > 0:
            loss = (it["stopPrice"] - it["currentPrice"]) / it["currentPrice"] * it["value"]
            max_loss += loss
            max_loss_items.append({
                "symbol": it["symbol"],
                "name":   it["name"],
                "lossPct": round((it["stopPrice"] - it["currentPrice"]) / it["currentPrice"] * 100, 1),
                "lossAmt": round(loss, 0),
            })

    return {
        "status": "OK",
        "market": market,
        "totalValue":  round(total_value, 0),
        "holdingCount": len(items_with_val),
        "sectors":     sectors,
        "maxLossSimulation": {
            "totalLoss":    round(max_loss, 0),
            "totalLossPct": round(max_loss / total_value * 100, 1) if total_value else 0,
            "items":        max_loss_items,
        } if max_loss_items else None,
        "concentration": {
            "top1Pct": sectors[0]["pct"] if sectors else 0,
            "top3Pct": sum(s["pct"] for s in sectors[:3]) if len(sectors) >= 3 else sum(s["pct"] for s in sectors),
            "warning": sectors[0]["pct"] > 40 if sectors else False,
        },
    }


def _is_executed_row(r: dict[str, Any]) -> bool:
    """두 가지 스키마(undated 메인파일 / dated 날짜파일)에서 체결 여부 판정."""
    # 날짜별 파일: result in {target_hit, stop_hit, close_exit}
    result = str(r.get("result") or r.get("outcome_result") or r.get("exitStatus") or "").strip()
    if result in {"TARGET", "target_hit", "TARGET_HIT", "WIN", "STOP", "STOP_FIRST", "stop_hit", "STOP_HIT", "LOSS", "HOLDING_EVAL", "close_exit", "TIME_EXIT", "time_exit"}:
        return True
    # 날짜별 파일: is_executed / execution_status
    if str(r.get("is_executed") or "").lower() in {"true", "1", "yes"}:
        return True
    if _validation_return(r) is not None:
        return True
    # 메인 파일: executionStatus
    exec_s = str(r.get("executionStatus") or "").strip()
    return exec_s in {"체결", "HIT", "완료", "executed", "EXECUTED", "filled", "FILLED"}


def _validation_return(r: dict[str, Any]) -> float | None:
    for key in ("returnPct", "realized_return_pct", "return_pct", "pnlPct", "net_pnl_pct", "gross_pnl_pct", "pnlText"):
        raw = _text(r, [key])
        if raw == "":
            continue
        value = _num(raw, None)  # type: ignore[arg-type]
        if value is not None:
            return value
    return None


def _is_completed_validation_row(r: dict[str, Any]) -> bool:
    result = str(r.get("result") or r.get("outcome_result") or r.get("exitStatus") or "").strip()
    if result in {"TARGET", "target_hit", "TARGET_HIT", "WIN", "STOP", "STOP_FIRST", "stop_hit", "STOP_HIT", "LOSS", "HOLDING_EVAL", "close_exit", "TIME_EXIT", "time_exit"}:
        return True
    if _validation_return(r) is not None:
        return True
    return bool(str(r.get("exitStatus") or r.get("exit_status") or "").strip()) and str(r.get("validationStatus") or "").upper() not in {"PENDING", "DATA_PENDING"}


def _is_pending_validation_row(r: dict[str, Any]) -> bool:
    state = str(r.get("result") or r.get("status") or r.get("validationStatus") or r.get("dataStatus") or "").strip().upper()
    if state in {"", "PENDING", "DATA_PENDING", "VALIDATABLE"}:
        return True
    return str(r.get("executionStatus") or r.get("execution_status") or "").strip() in {"대기", "PENDING"}


def _is_not_executed_validation_row(r: dict[str, Any]) -> bool:
    state = str(r.get("result") or r.get("outcome_result") or r.get("executionStatus") or r.get("execution_status") or "").strip().upper()
    return state in {"NOT_EXECUTED", "NO_TOUCH", "MISSED_ENTRY", "UNEXECUTED", "진입가 미도달"}


def _validation_row_key(r: dict[str, Any]) -> str:
    explicit = str(r.get("predictionId") or r.get("journal_id") or r.get("id") or "").strip()
    if explicit:
        return explicit
    return "|".join([
        str(r.get("market") or "").strip().lower(),
        str(r.get("mode") or "").strip().lower(),
        str(r.get("horizon") or "").strip().lower(),
        str(r.get("symbol") or r.get("ticker") or "").strip().upper(),
        str(r.get("createdAt") or r.get("as_of_date") or r.get("generatedAt") or r.get("validationDate") or "").strip(),
        str(r.get("entry") or r.get("entryPrice") or "").strip(),
        str(r.get("target") or r.get("targetPrice") or "").strip(),
        str(r.get("stop") or r.get("stopPrice") or "").strip(),
    ])


def _validation_sample_status(completed: int) -> str:
    if completed <= 0:
        return "NO_EVALUATED_ROWS"
    if completed < 10:
        return "VERY_LOW_SAMPLE"
    if completed < 30:
        return "LOW_SAMPLE"
    return "OK"


def _is_win_row(r: dict[str, Any]) -> bool:
    result = str(r.get("result") or r.get("outcome_result") or r.get("exitStatus") or "").strip()
    result_upper = result.upper()
    target_hit = str(r.get("targetHit") or r.get("target_hit") or "").strip().lower() in {"true", "1", "yes", "y"}
    stop_hit = str(r.get("stopHit") or r.get("stop_hit") or "").strip().lower() in {"true", "1", "yes", "y"}
    if stop_hit or result_upper in {"STOP", "STOP_FIRST", "STOP_HIT", "LOSS"}:
        return False
    if target_hit:
        return True
    if result in {"TARGET", "target_hit", "TARGET_HIT", "WIN", "목표달성", "성공", "TIME_EXIT_PROFIT"}:
        return True
    # 기간 만료(close_exit)는 실현 수익이 양수일 때만 승으로 인정
    if result in {"HOLDING_EVAL", "close_exit", "TIME_EXIT", "time_exit"}:
        pnl = _validation_return(r)
        return pnl > 0
    return False


def _is_loss_row(r: dict[str, Any]) -> bool:
    result = str(r.get("result") or r.get("outcome_result") or r.get("exitStatus") or "").strip()
    if str(r.get("stopHit") or r.get("stop_hit") or "").strip().lower() in {"true", "1", "yes", "y"}:
        return True
    if result in {"STOP", "STOP_FIRST", "stop_hit", "STOP_HIT", "LOSS", "손절", "실패"}:
        return True
    if result in {"HOLDING_EVAL", "close_exit", "TIME_EXIT", "time_exit"}:
        pnl = _validation_return(r)
        return pnl is not None and pnl < 0
    return False


def _virtual_validation_rows(repo: Path, market: str, mode: str, horizon: str) -> list[dict[str, Any]]:
    rows = _read_csv(repo / "reports" / "virtual_validation_results.csv", 200000)
    out: list[dict[str, Any]] = []
    for row in rows:
        if str(row.get("market") or "").lower() != market:
            continue
        if str(row.get("mode") or "").lower() != mode:
            continue
        if str(row.get("horizon") or "").lower() != horizon:
            continue
        row = dict(row)
        row.setdefault("_source_file", "virtual_validation_results.csv")
        out.append(row)
    return out


def _is_placeholder_completion(r: dict[str, Any]) -> bool:
    """close_exit rows with near-zero return are coverage-gap artifacts.

    These appear when the validation pipeline runs on the same day the
    recommendation was generated (no actual holding period), recording only
    the round-trip transaction cost (~-0.09%).  They count as 'completed'
    and as 'losses' by _is_completed_validation_row / _is_loss_row, but carry
    no meaningful performance signal -- they inflate the completed count and
    depress avgReturn without reflecting real strategy outcomes.

    Threshold 0.15 % covers the KR round-trip cost of ~0.09 % and any
    minor intraday bid-ask variation on a zero-movement position.
    """
    result = str(r.get("result") or "").strip().lower()
    if result != "close_exit":
        return False
    ret = _validation_return(r)
    return ret is not None and abs(ret) <= 0.15


def _validation_dashboard_payload(market: str) -> dict[str, Any]:
    """9가지 전략 조합의 검증 통계 + 생애주기 요약.
    메인 파일(undated) + 날짜별 파일(YYYYMMDD) 모두 집계.
    """
    requested_market = _market_norm(market)
    cache_key = f"validation-dashboard:{requested_market}"
    cached, payload = _ttl_get(cache_key, 60)
    if cached:
        return payload
    markets = ("kr", "us") if requested_market == "all" else (requested_market,)
    repo   = _repo_root()
    MODES_    = ("conservative", "balanced", "aggressive")
    HORIZONS_ = ("short", "swing", "mid")

    # ── 검증 통계
    stats: dict[str, Any] = {}
    source_files: set[str] = set()
    for m in MODES_:
        for h in HORIZONS_:
            key = f"{m}_{h}"
            reports_dir = repo / "reports"

            # 메인 파일 + 날짜별 파일 모두 수집
            all_rows: list[dict[str, Any]] = []
            seen: set[str] = set()

            for mk in markets:
                base_name = f"mone_v36_final_trade_validation_{mk}_{m}_{h}"
                for path in sorted(reports_dir.glob(f"{base_name}*.csv"), key=lambda p: p.name):
                    for row in _read_csv(path, 100000):
                        row = dict(row)
                        row.setdefault("market", mk)
                        row.setdefault("mode", m)
                        row.setdefault("horizon", h)
                        row["_source_file"] = path.name
                        row_key = _validation_row_key(row)
                        if row_key in seen:
                            continue
                        seen.add(row_key)
                        all_rows.append(row)
                        source_files.add(path.name)
                for row in _virtual_validation_rows(repo, mk, m, h):
                    row_key = _validation_row_key(row)
                    if row_key in seen:
                        continue
                    seen.add(row_key)
                    all_rows.append(row)
                    source_files.add(str(row.get("_source_file") or "virtual_validation_results.csv"))

            completed = [r for r in all_rows if _is_completed_validation_row(r)]
            executed = [r for r in all_rows if _is_executed_row(r)]
            win       = [r for r in completed if _is_win_row(r)]
            lose      = [r for r in completed if _is_loss_row(r)]
            rets: list[float] = []
            for r in completed:
                v = _validation_return(r)
                if v is not None:
                    rets.append(v)

            pending_count = len([r for r in all_rows if _is_pending_validation_row(r) and not _is_completed_validation_row(r)])
            not_executed_count = len([r for r in all_rows if _is_not_executed_validation_row(r)])

            # Meaningful rows exclude same-day close_exit placeholders (coverage-gap artifacts)
            meaningful = [r for r in completed if not _is_placeholder_completion(r)]
            meaningful_wins = [r for r in meaningful if _is_win_row(r)]
            meaningful_rets: list[float] = []
            for r in meaningful:
                v = _validation_return(r)
                if v is not None:
                    meaningful_rets.append(v)
            placeholder_count = len(completed) - len(meaningful)

            stats[key] = {
                "mode":      m,
                "horizon":   h,
                "total":     len(all_rows),
                "completed": len(completed),
                "evaluated":  len(completed),
                "executed":   len(executed),
                "wins":      len(win),
                "losses":    len(lose),
                "winRate":   round(len(win) / len(completed) * 100, 1) if completed else None,
                "avgReturn": round(sum(rets) / len(rets), 2) if rets else None,
                "meaningfulCompleted": len(meaningful),
                "placeholderCount": placeholder_count,
                "meaningfulWinRate": round(len(meaningful_wins) / len(meaningful) * 100, 1) if meaningful else None,
                "meaningfulAvgReturn": round(sum(meaningful_rets) / len(meaningful_rets), 2) if meaningful_rets else None,
                "pendingCount": pending_count,
                "pending": pending_count,
                "notExecutedCount": not_executed_count,
                "sampleStatus": _validation_sample_status(len(completed)),
                "lowSample": len(completed) < 30,
            }

    # The validation files include target-touch diagnostics, which can count a
    # row as a win even when its realized exit was a stop. Surface the realized
    # forward-return metrics separately so user-facing screens never mix bases.
    realized_rates_doc = _load_strategy_win_rates()
    realized_market_rates = (realized_rates_doc.get("byMarket") or {}).get(requested_market) or {}
    realized_rate_source = "strategy_win_rates.json:byMarket"
    if not realized_market_rates and requested_market in {"kr", "us"} and not realized_rates_doc.get("byMarket"):
        realized_market_rates = realized_rates_doc
        realized_rate_source = "strategy_win_rates.json:legacy"
    for key, stat in stats.items():
        sample_count = int(_num((realized_market_rates.get("sampleCounts") or {}).get(key), 0) or 0)
        observed_rate = _num((realized_market_rates.get("observedWinRates") or {}).get(key), None)
        realized_avg_return = _num((realized_market_rates.get("averageReturnPct") or {}).get(key), None)
        if sample_count > 0 and observed_rate is not None:
            stat["realizedCompleted"] = sample_count
            stat["realizedWinRate"] = round(observed_rate * 100, 1)
            stat["realizedAvgReturn"] = realized_avg_return
            stat["realizedPerformanceSource"] = realized_rate_source

    # ── 생애주기 (virtual_prediction_ledger.csv)
    lifecycle: list[dict[str, Any]] = []
    for p in [repo / "reports" / "virtual_prediction_ledger.csv", repo / "virtual_prediction_ledger.csv"]:
        rows = _read_csv(p, 10000)
        if rows:
            for row in rows[:100]:
                if requested_market != "all" and str(row.get("market") or "").lower() != requested_market:
                    continue
                status = str(row.get("status") or "PENDING").strip()
                lifecycle.append({
                    "predictionId": row.get("predictionId", ""),
                    "symbol":   row.get("symbol", ""),
                    "name":     row.get("name", ""),
                    "market":   row.get("market", requested_market),
                    "mode":     row.get("mode", ""),
                    "horizon":  row.get("horizon", ""),
                    "createdAt": row.get("createdAt", ""),
                    "validationDueDate": row.get("validationDueDate", ""),
                    "status":   status,
                    "returnPct": _num(_text(row, ["returnPct", "return_pct"])) if status not in {"PENDING"} else None,
                    "result":   _text(row, ["result", "exitStatus"]),
                    "entryPrice": _num(_text(row, ["entryPrice", "entry"])),
                    "targetPrice": _num(_text(row, ["targetPrice", "target"])),
                    "stopPrice":  _num(_text(row, ["stopPrice", "stop"])),
                })
            break

    # 전체 통계 요약
    all_stats = list(stats.values())
    total_win  = sum(s["wins"] for s in all_stats)
    total_done = sum(s["completed"] for s in all_stats)
    overall_wr = round(total_win / total_done * 100, 1) if total_done else None
    realized_stats = [s for s in all_stats if s.get("realizedCompleted")]
    realized_completed = sum(int(s["realizedCompleted"]) for s in realized_stats)
    realized_wins = sum(round(int(s["realizedCompleted"]) * float(s["realizedWinRate"]) / 100) for s in realized_stats)
    realized_overall_wr = round(realized_wins / realized_completed * 100, 1) if realized_completed else None

    payload = {
        "status": "OK",
        "market": requested_market,
        "generatedAt": datetime.now().isoformat(),
        "stats": stats,
        "summary": {
            "overallWinRate": overall_wr,
            "totalCompleted": total_done,
            "totalPending":   sum(s["pendingCount"] for s in all_stats),
            "totalWins": total_win,
            "totalNotExecuted": sum(s["notExecutedCount"] for s in all_stats),
            "realizedCompleted": realized_completed or None,
            "realizedWins": realized_wins or None,
            "realizedOverallWinRate": realized_overall_wr,
            "realizedPerformanceSource": realized_rate_source if realized_completed else None,
            "sampleStatus": _validation_sample_status(total_done),
            "lowSample": total_done < 30,
            "basis": "completed entry-touch validations only; pending and not-executed rows are excluded from win-rate denominator",
            "sourceFiles": sorted(source_files)[:80],
        },
        "lifecycle": lifecycle,
    }
    _ttl_set(cache_key, payload)
    return payload


def _disclosure_calendar_payload(market: str, days: int = 30) -> dict[str, Any]:
    """보유/관심종목 공시 캘린더. 최근 N일 + 향후 공시를 날짜별로 그룹화."""
    market = _market_norm(market)
    repo   = _repo_root()

    # 보유/관심 심볼 수집
    tracked: set[str] = set()
    for p in [repo / f"holdings_{market}.csv", repo / f"watchlist_{market}.csv",
              repo / f"watchlist_{market}_growth.csv"]:
        for row in _read_csv(p, 50000):
            sym = _symbol(row, market)
            if sym:
                tracked.add(sym)

    # 공시 파일 로드
    disc_path = repo / "data" / "disclosures" / f"disclosures_{market}.csv"
    all_disc  = _read_csv(disc_path, 100000)

    # 날짜 범위
    from_date = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    to_date   = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")

    # 관련 공시 필터링 + 날짜별 그룹화
    by_date: dict[str, list[dict[str, Any]]] = {}
    for row in all_disc:
        sym  = _symbol(row, market)
        date = _text(row, ["date", "Date", "rcept_dt"]) or ""
        # date 형식 정규화 (YYYYMMDD → YYYY-MM-DD)
        if len(date) == 8 and date.isdigit():
            date = f"{date[:4]}-{date[4:6]}-{date[6:]}"
        if not (from_date <= date <= to_date):
            continue

        title    = _text(row, ["title", "report_nm"])
        name     = _text(row, ["name", "stockName", "corp_name"])
        url      = _text(row, ["url", "rcept_no"])
        in_watch = sym in tracked

        # 실적/주요공시 분류
        kind = "기타"
        if any(k in title for k in ["분기보고서", "사업보고서", "반기보고서", "실적"]):
            kind = "실적"
        elif any(k in title for k in ["합병", "인수", "분할", "유상증자", "무상증자"]):
            kind = "주요공시"
        elif any(k in title for k in ["배당", "자사주"]):
            kind = "배당/자사주"

        item = {
            "symbol": sym, "name": name, "title": title,
            "date": date, "kind": kind, "url": url,
            "inWatchlist": in_watch,
        }
        by_date.setdefault(date, []).append(item)

    # 날짜별 정렬 + 관심/보유 종목 우선
    calendar_days = []
    for date in sorted(by_date.keys()):
        items_for_day = by_date[date]
        items_for_day.sort(key=lambda x: (0 if x["inWatchlist"] else 1, x["kind"]))
        is_past = date < datetime.now().strftime("%Y-%m-%d")
        calendar_days.append({
            "date":      date,
            "isPast":    is_past,
            "isToday":   date == datetime.now().strftime("%Y-%m-%d"),
            "count":     len(items_for_day),
            "watched":   sum(1 for i in items_for_day if i["inWatchlist"]),
            "items":     items_for_day[:20],
        })

    return {
        "status": "OK" if calendar_days else "NO_DATA",
        "market": market,
        "fromDate": from_date,
        "toDate":   to_date,
        "totalDisclosures": sum(len(d["items"]) for d in calendar_days),
        "watchedCount": sum(d["watched"] for d in calendar_days),
        "calendar": calendar_days,
    }


def _watchlist_csv_path(market: str) -> Path:
    return _repo_root() / f"watchlist_{market}.csv"


def _watchlist_groups_payload(market: str) -> dict[str, Any]:
    """관심종목 그룹(group 필드) 목록과 소속 종목 반환."""
    market = _market_norm(market)
    path   = _watchlist_csv_path(market)
    rows   = _read_csv(path, 100000)

    groups: dict[str, list[dict[str, Any]]] = {"미분류": []}
    for row in rows:
        sym   = _symbol(row, market)
        name  = _text(row, ["name", "stockName"])
        group = str(row.get("group") or "").strip() or "미분류"
        groups.setdefault(group, []).append({"symbol": sym, "name": name})

    items = [{"group": g, "count": len(v), "symbols": v} for g, v in groups.items() if v]
    items.sort(key=lambda x: (0 if x["group"] == "미분류" else 1, x["group"]))
    return {"status": "OK", "market": market, "count": len(items), "items": items,
            "groups": [i["group"] for i in items]}


def _watchlist_set_group_payload(data: dict[str, Any]) -> dict[str, Any]:
    """관심종목 한 종목의 group 필드를 업데이트."""
    market = _market_norm(str(data.get("market") or "kr"))
    symbol = str(data.get("symbol") or "").strip()
    group  = str(data.get("group") or "").strip()
    path   = _watchlist_csv_path(market)
    rows   = _read_csv(path, 100000)

    if not rows or not symbol:
        return {"status": "ERROR", "error": "symbol 또는 watchlist 없음"}

    updated = 0
    new_rows: list[dict[str, str]] = []
    for row in rows:
        sym = _symbol(row, market)
        if sym == symbol or sym.lstrip("0") == symbol.lstrip("0"):
            row = dict(row)
            row["group"] = group
            updated += 1
        new_rows.append(row)

    if updated == 0:
        return {"status": "NOT_FOUND", "symbol": symbol}

    # 필드 목록 확보 (group 없으면 추가)
    fieldnames = list(rows[0].keys())
    if "group" not in fieldnames:
        fieldnames.append("group")

    path.parent.mkdir(parents=True, exist_ok=True)
    import csv as _csv
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = _csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for r in new_rows:
            writer.writerow({k: r.get(k, "") for k in fieldnames})

    return {"status": "OK", "symbol": symbol, "group": group, "updated": updated}


def _sectors_list_payload(market: str) -> dict[str, Any]:
    """sector_map에서 고유 섹터 목록 반환."""
    market = _market_norm(market)
    sectors: dict[str, int] = {}
    symbols: dict[str, list[dict[str, str]]] = {}
    for row in _sector_rows(market):
        sec = row["sector"]
        sectors[sec] = sectors.get(sec, 0) + 1
        symbols.setdefault(sec, []).append({
            "symbol": row["symbol"],
            "name": row.get("name") or row["symbol"],
            "market": row.get("market") or market,
        })
    items = sorted([{"sector": k, "count": v, "symbols": symbols.get(k, [])} for k, v in sectors.items()],
                   key=lambda x: -x["count"])
    return {"status": "OK", "market": market, "count": len(items), "items": items}


def _watchlist_scored_payload(market: str, mode: str, horizon: str) -> dict[str, Any]:
    """관심종목을 quant overlay로 점수화해 반환. 추가 추천/제거 제안 포함."""
    market  = _market_norm(market)
    mode    = _mode_norm(mode)
    horizon = _horizon_norm(horizon)

    # 관심종목 심볼 수집
    watch_syms: list[str] = []
    watch_names: dict[str, str] = {}
    for p in [
        _repo_root() / f"watchlist_{market}.csv",
        _repo_root() / f"data/watchlist_{market}.csv",
    ]:
        for row in _read_csv(p, 10000):
            sym = _symbol(row, market)
            if sym and sym not in watch_syms:
                watch_syms.append(sym)
                watch_names[sym] = _text(row, ["name", "stockName", "company_name", "종목명"]) or sym

    if not watch_syms:
        return {"status": "NO_DATA", "market": market, "items": [], "count": 0}

    # 추천 파일에서 해당 종목 데이터 수집
    reco_map: dict[str, dict[str, Any]] = {}
    path = _repo_root() / "reports" / f"mone_v36_final_recommendations_{market}_{mode}_{horizon}.csv"
    for row in _read_csv(path, 50000):
        sym = _symbol(row, market)
        if sym and sym not in reco_map:
            reco_map[sym] = row

    # 현재가 인덱스
    quotes = _quote_index(market)

    scored: list[dict[str, Any]] = []
    for sym in watch_syms:
        row = reco_map.get(sym, {})
        quote = quotes.get(sym, {})
        current = _num(_text(quote, ["currentPrice", "current_price", "last_price"]))
        if not current:
            current = _num(_text(row, ["currentPrice", "current_price"]))

        ev         = _num(_text(row, ["expectedValue", "ev"]))
        final_score = _num(_text(row, ["finalScore", "opportunityScore", "score"]))
        decision   = _text(row, ["decisionBucket"]) or "관찰"
        ev_neg     = ev < 0 if _text(row, ["expectedValue"]) else False
        entry      = _num(_text(row, ["entry", "entryPrice"]))
        target     = _num(_text(row, ["target", "targetPrice"]))
        stop_price = _num(_text(row, ["stop", "stopPrice"]))
        rr         = _num(_text(row, ["rrActual", "rr"]))
        prob       = _num(_text(row, ["probability"])) or 55.0
        supply     = _text(row, ["supplySignal"]) or "NEUTRAL"
        tags       = _text(row, ["surgeLabel", "strategyTags"])

        # 관심종목 선별 제안 (데이터 있을 때만)
        suggestion: str
        if not row:
            suggestion = "데이터 없음"
        elif decision == "오늘 진입" and not ev_neg:
            suggestion = "즉시 진입 검토"
        elif decision == "대기 관찰":
            suggestion = "타이밍 대기"
        elif ev_neg or final_score < 40:
            suggestion = "제거 고려"
        else:
            suggestion = "모니터링"

        scored.append({
            "symbol":       sym,
            "name":         watch_names.get(sym, sym),
            "market":       market,
            "currentPrice": current,
            "entry":        entry,
            "stop":         stop_price,
            "target":       target,
            "finalScore":   final_score,
            "expectedValue": ev,
            "evNegative":   ev_neg,
            "rrActual":     rr,
            "probability":  prob,
            "decisionBucket": decision,
            "supplySignal": supply,
            "surgeLabel":   tags,
            "suggestion":   suggestion,
            "inReco":       bool(row),
        })

    scored.sort(key=lambda x: (
        0 if x["suggestion"] == "즉시 진입 검토" else
        1 if x["suggestion"] == "타이밍 대기" else
        2 if x["suggestion"] == "모니터링" else
        3 if x["suggestion"] == "데이터 없음" else 4,
        -x["finalScore"],
    ))

    return {
        "status": "OK",
        "market": market,
        "mode": mode,
        "horizon": horizon,
        "count": len(scored),
        "items": scored,
        "summary": {
            "immediate": sum(1 for x in scored if x["suggestion"] == "즉시 진입 검토"),
            "waiting":   sum(1 for x in scored if x["suggestion"] == "타이밍 대기"),
            "monitor":   sum(1 for x in scored if x["suggestion"] == "모니터링"),
            "remove":    sum(1 for x in scored if x["suggestion"] == "제거 고려"),
            "noData":    sum(1 for x in scored if x["suggestion"] == "데이터 없음"),
        },
    }


def _home_summary_payload(market: str, limit_per_cell: int) -> dict[str, Any]:
    """
    홈화면용 통합 페이로드.
    9개 추천 조합 + 보유종목 + 마켓 레짐을 단일 응답으로 반환.
    """
    market = _market_norm(market)
    MODES    = ("conservative", "balanced", "aggressive")
    HORIZONS = ("short", "swing", "mid")

    matrix: dict[str, Any] = {}
    market_regime: dict[str, Any] = {}

    def _normalize_date_text(value: Any) -> str:
        raw = _text({"v": value}, ["v"], "")
        if len(raw) == 8 and raw.isdigit():
            return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
        return raw

    def _regime_with_home_aliases(payload: dict[str, Any]) -> dict[str, Any]:
        if not payload:
            return {}
        normalized = dict(payload)
        benchmark = normalized.get("benchmark")
        if not benchmark:
            benchmark = "KOSPI" if market == "kr" else "NASDAQ"
        normalized["benchmark"] = benchmark
        if normalized.get("current") is None:
            normalized["current"] = normalized.get("kospiLatest")
        if normalized.get("ma20") is None:
            normalized["ma20"] = normalized.get("kospiMa20")
        if normalized.get("distanceMa20Pct") is None:
            normalized["distanceMa20Pct"] = normalized.get("distanceToMa20Pct")
        return normalized

    def _fill_home_decision_metrics(item: dict[str, Any]) -> dict[str, Any]:
        out = dict(item or {})
        entry = _num(out.get("entryPrice") or out.get("entry"))
        stop = _num(out.get("stopLoss") or out.get("stop"))
        target = _num(out.get("targetPrice") or out.get("target"))
        prob_pct = _num(
            out.get("probability")
            or out.get("probabilityText")
            or out.get("probShort")
            or out.get("probSwing")
            or out.get("probMid")
        )
        score = _num(out.get("finalScore") or out.get("finalRankScore") or out.get("quantScore"), None)
        if score is not None:
            out.setdefault("finalScore", round(score, 1))
            out.setdefault("finalRankScore", round(score, 1))
        if entry and stop and target and entry > 0:
            gain_pct = (target - entry) / entry * 100.0
            loss_pct = abs((entry - stop) / entry * 100.0)
            if loss_pct > 0 and _num(out.get("rrActual") or out.get("riskRewardRatio") or out.get("rr"), None) is None:
                rr = gain_pct / loss_pct
                out["rrActual"] = round(rr, 2)
                out["riskRewardRatio"] = round(rr, 2)
            if prob_pct is not None and _num(out.get("expectedValue") or out.get("ev"), None) is None:
                p = max(0.0, min(prob_pct / 100.0, 1.0))
                ev = p * gain_pct - (1.0 - p) * loss_pct
                out["expectedValue"] = round(ev, 2)
                out["expectedValueText"] = f"{ev:+.1f}%"
        return out

    def _ohlcv_price_change_ref(symbol: str) -> dict[str, Any]:
        sym = str(symbol or "").strip().upper()
        if not sym:
            return {}
        rows = _ohlcv_rows_for(market, sym)
        closes: list[tuple[str, float]] = []
        for row in rows:
            close = _num(_text(row, ["close", "Close", "stck_clpr", "종가"], ""))
            date = _normalize_date_text(_text(row, ["date", "Date", "tradeDate", "날짜"], ""))
            if close and close > 0:
                closes.append((date, close))
        closes.sort(key=lambda item: item[0])
        if len(closes) < 2:
            return {}
        prev_date, prev_close = closes[-2]
        latest_date, latest_close = closes[-1]
        if prev_close <= 0:
            return {}
        change_pct = (latest_close - prev_close) / prev_close * 100
        return {
            "ohlcvCount": len(closes),
            "ohlcvLatestDate": latest_date,
            "currentPrice": latest_close,
            "currentPriceText": _price_text(latest_close, market),
            "currentPriceSource": "ohlcv_close",
            "currentPriceDate": latest_date,
            "prevClose": prev_close,
            "prevCloseText": _price_text(prev_close, market),
            "prevCloseSource": "ohlcv_prev_close",
            "prevCloseDate": prev_date,
            "changePct": change_pct,
            "changePctText": f"{'+' if change_pct > 0 else ''}{change_pct:.2f}%",
            "changePctSource": "ohlcv_latest_vs_previous_close",
        }

    def _enrich_home_item_with_ohlcv_change(item: dict[str, Any]) -> dict[str, Any]:
        out = dict(item or {})
        symbol = str(out.get("symbol") or out.get("code") or out.get("ticker") or "").strip().upper()
        ref = _ohlcv_price_change_ref(symbol)
        quote = _quote_index(market).get(symbol, {}) if symbol else {}
        quote_price = _num(_text(quote, ["currentPrice", "current_price", "last_price", "price", "last"], ""))
        if not ref and not quote_price:
            return out
        current = _num(out.get("currentPrice"))
        prev_close = _num(out.get("prevClose"))

        if quote_price and quote_price > 0:
            price_date = _text(quote, ["priceSourceDate", "priceTime", "updated_at", "timestamp"], "")
            out["currentPrice"] = quote_price
            out["currentPriceText"] = _price_text(quote_price, market)
            out["currentPriceSource"] = "api"
            out["currentPriceDate"] = price_date
            out["priceSource"] = _text(quote, ["priceSource", "source"], "") or "quote_snapshot"
            out["priceSourceType"] = _text(quote, ["priceSourceType"], "") or "quote_snapshot"
            out["dataStatus"] = out.get("dataStatus") or "NORMAL"
            out["priceDataStatus"] = out.get("priceDataStatus") or "NORMAL"
            current = quote_price
        elif ref and not current:
            out["currentPrice"] = ref["currentPrice"]
            out["currentPriceText"] = ref["currentPriceText"]
            out["currentPriceSource"] = ref["currentPriceSource"]
            out["currentPriceDate"] = ref["currentPriceDate"]

        quote_prev = _num(_text(quote, ["prevClose", "previousClose", "prev_close", "basePrice", "stck_prdy_clpr"], ""))
        if quote_prev and quote_prev > 0:
            out["prevClose"] = quote_prev
            out["prevCloseText"] = _price_text(quote_prev, market)
            out["prevCloseSource"] = out.get("priceSource") or "quote_snapshot"
            out["prevCloseDate"] = _text(quote, ["priceSourceDate", "priceTime", "updated_at", "timestamp"], "")[:10]
            prev_close = quote_prev
        elif ref and not prev_close:
            out["prevClose"] = ref["prevClose"]
            out["prevCloseText"] = ref["prevCloseText"]
            out["prevCloseSource"] = ref["prevCloseSource"]
            out["prevCloseDate"] = ref["prevCloseDate"]
        basis_current = _num(out.get("currentPrice")) or (ref.get("currentPrice") if ref else None)
        basis_prev = _num(out.get("prevClose")) or (ref.get("prevClose") if ref else None)
        if basis_current and basis_prev and basis_prev > 0:
            change_pct = (basis_current - basis_prev) / basis_prev * 100
            out["changePct"] = change_pct
            out["changePctText"] = f"{'+' if change_pct > 0 else ''}{change_pct:.2f}%"
            out["changePctSource"] = "current_vs_previous_close"
        if ref:
            out.setdefault("ohlcvCount", ref["ohlcvCount"])
            out.setdefault("ohlcvLatestDate", ref["ohlcvLatestDate"])
        return _fill_home_decision_metrics(out)

    for mode in MODES:
        for horizon in HORIZONS:
            key = f"{mode}_{horizon}"
            try:
                _ver = _reco_file_version(market, mode, horizon)
                payload = _recommendations_payload_cached(market, mode, horizon, limit_per_cell, False, _ver)
                # The home screen must not turn an empty publishable set into an
                # empty market.  Surface cache-backed observations with their
                # blocked status, never as entries, so users can still inspect
                # strong research candidates and why execution is denied.
                if not payload.get("items"):
                    observation_payload = _precomputed_observation_fallback(market, mode, horizon, limit_per_cell)
                    if observation_payload.get("items"):
                        payload = observation_payload
                # 마켓 레짐은 balanced_swing 응답에서 우선 획득
                if not market_regime and payload.get("marketRegime", {}).get("regime"):
                    market_regime = _regime_with_home_aliases(payload["marketRegime"])
                items = [_enrich_home_item_with_ohlcv_change(item) for item in payload.get("items", [])]
                matrix[key] = {
                    "mode": mode,
                    "horizon": horizon,
                    "status": payload.get("status", "OK"),
                    "count": payload.get("count", len(items)),
                    "evHardFiltered": payload.get("evHardFiltered", 0),
                    "items": items[:limit_per_cell],
                }
            except Exception as exc:
                matrix[key] = {"mode": mode, "horizon": horizon, "status": "ERROR", "error": str(exc), "items": []}

    # 보유종목
    holdings_data: dict[str, Any] = {}
    try:
        from app.engine.mone_v802_holdings_clean import holdings_clean_payload
        holdings_data = holdings_clean_payload(market=market, limit=30)
    except Exception:
        holdings_data = {"items": [], "summary": {}}

    # 마켓 레짐 (아직 없으면 별도 로드)
    if not market_regime:
        try:
            from app.engine.quant_scanner import load_market_regime
            market_regime = _regime_with_home_aliases(load_market_regime(_repo_root(), market))
        except Exception:
            pass

    # ── 데이터 헬스 요약
    data_health: dict[str, Any] = {}
    try:
        cov = _scan_coverage(market)
        repo = _repo_root()

        # OHLCV 최신 날짜 (전 파일 기준으로 마지막 거래일 집계)
        ohlcv_dates: list[str] = []
        ohlcv_dir = repo / "data" / "market" / "ohlcv"
        if ohlcv_dir.exists():
            for p in ohlcv_dir.glob(f"{market}_*_daily.csv"):
                rows = _read_csv(p)
                if rows:
                    d = _normalize_date_text(_text(rows[-1], ["date", "Date", "날짜"], ""))
                    if d:
                        ohlcv_dates.append(d)
        ohlcv_latest = max(ohlcv_dates) if ohlcv_dates else None

        # 추천 파일 생성 시각. Status JSON can lag behind regenerated CSVs, so
        # prefer the newest app-facing recommendation CSV mtime for UI freshness.
        reco_gen_time: str | None = None
        reco_mtimes: list[float] = []
        for p in (repo / "reports").glob(f"mone_v36_final_recommendations_{market}_*.csv"):
            try:
                reco_mtimes.append(p.stat().st_mtime)
            except Exception:
                pass
        if reco_mtimes:
            reco_gen_time = datetime.fromtimestamp(max(reco_mtimes)).isoformat()
        for status_path in [
            repo / "reports" / f"{market}_recommendation_gen_status.json",
            repo / f"{market}_recommendation_gen_status.json",
        ]:
            if reco_gen_time:
                break
            if status_path.exists():
                try:
                    import json as _json
                    with status_path.open("r", encoding="utf-8") as f:
                        st = _json.load(f)
                    reco_gen_time = st.get("generatedAt") or st.get("completedAt") or st.get("timestamp")
                except Exception:
                    pass
                break

        data_health = {
            "kisLiveCount":    cov.get("quoteCoverageCount", 0),
            "kisTargetCount":  cov.get("quoteTargetCount", 0),
            "ohlcvCount":      cov.get("ohlcvSymbolCount", 0),
            "ohlcvLatestDate": ohlcv_latest,
            "marketRegimeDate": market_regime.get("asOf") if isinstance(market_regime, dict) else None,
            "marketRegimeSource": market_regime.get("source") if isinstance(market_regime, dict) else None,
            "recoGeneratedAt": reco_gen_time,
            "scanScope":       cov.get("universeScope", "CURATED_UNIVERSE"),
        }
    except Exception:
        pass

    return {
        "status": "OK",
        "market": market,
        "generatedAt": datetime.now().isoformat(),
        "matrix": matrix,
        "holdings": {
            "items": holdings_data.get("items", [])[:20],
            "summary": holdings_data.get("summary") or {},
        },
        "marketRegime": market_regime,
        "dataHealth": data_health,
    }


def register_mone_v65_api_stabilizer(app: Any) -> None:
    paths = {
        "/api/symbols",
        "/api/final/symbols",
        "/api/watchlist",
        "/api/watchlist/scored",
        "/api/sectors",
        "/api/disclosure-calendar",
        "/api/holdings-edit",
        "/api/holdings-edit/save",
        "/api/watchlist-edit",
        "/api/watchlist-edit/save",
        "/api/watchlist/groups",
        "/api/watchlist/set-group",
        "/api/company-analysis",
        "/api/data/audit",
        "/api/health/github",
        "/api/home/summary",
        "/api/validation/dashboard",
        "/api/validation/recommendations",
        "/api/validation/recommendations/snapshot",
        "/api/validation/recommendations/summary",
        "/api/validation/recommendations/by-signal",
        "/api/risk/sector-exposure",
        "/api/risk/benchmark",
        "/api/chart/index/{index_symbol}",
        "/api/portfolio/nav",
        "/api/risk/correlation",
        "/api/journal",
        "/api/journal/add",
        "/api/final/recommendations",
        "/api/v1/candidates",
        "/api/reports/premarket",
        "/api/reports/intraday",
        "/api/predictions/table",
        "/api/virtual/ledger",
        "/api/virtual/validation",
    }
    app.router.routes = [route for route in app.router.routes if not (isinstance(route, APIRoute) and getattr(route, "path", "") in paths)]

    @app.get("/api/symbols")
    def symbols(market: str = Query("all"), q: str = Query(""), watchOnly: bool = Query(False), limit: int = Query(10000)) -> dict[str, Any]:
        return _safe_payload(lambda: _symbols_payload(market, q, watchOnly, limit), "/api/symbols")

    @app.get("/api/final/symbols")
    def final_symbols(market: str = Query("all"), q: str = Query(""), watchOnly: bool = Query(False), limit: int = Query(10000)) -> dict[str, Any]:
        return _safe_payload(lambda: _symbols_payload(market, q, watchOnly, limit), "/api/final/symbols")

    @app.get("/api/watchlist")
    def watchlist(market: str = Query("all"), limit: int = Query(10000)) -> dict[str, Any]:
        return _safe_payload(lambda: _symbols_payload(market, "", True, limit), "/api/watchlist")

    @app.get("/api/disclosure-calendar")
    def disclosure_calendar(market: str = Query("kr"), days: int = Query(30)) -> dict[str, Any]:
        return _safe_payload(lambda: _disclosure_calendar_payload(market, days), "/api/disclosure-calendar")

    @app.get("/api/sectors")
    def sectors_list(market: str = Query("kr")) -> dict[str, Any]:
        return _safe_payload(lambda: _sectors_list_payload(market), "/api/sectors")

    @app.get("/api/watchlist/scored")
    def watchlist_scored(market: str = Query("kr"), mode: str = Query("balanced"), horizon: str = Query("swing")) -> dict[str, Any]:
        return _safe_payload(lambda: _watchlist_scored_payload(market, mode, horizon), "/api/watchlist/scored")


    @app.get("/api/holdings-edit")
    def holdings_edit(market: str = Query("all")) -> dict[str, Any]:
        items = _read_edit_rows("holdings", market)
        return _safe_payload(lambda: {"status": "OK", "kind": "holdings", "market": _market_norm(market), "items": items, "count": len(items)}, "/api/holdings-edit")

    @app.post("/api/holdings-edit/save")
    def holdings_edit_save(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return _safe_payload(lambda: _save_edit_rows("holdings", payload), "/api/holdings-edit/save")

    @app.get("/api/watchlist/groups")
    def watchlist_groups(market: str = Query("kr")) -> dict[str, Any]:
        return _safe_payload(lambda: _watchlist_groups_payload(market), "/api/watchlist/groups")

    @app.post("/api/watchlist/set-group")
    def watchlist_set_group(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return _safe_payload(lambda: _watchlist_set_group_payload(payload), "/api/watchlist/set-group")

    @app.get("/api/watchlist-edit")
    def watchlist_edit(market: str = Query("all")) -> dict[str, Any]:
        items = _read_edit_rows("watchlist", market)
        return _safe_payload(lambda: {"status": "OK", "kind": "watchlist", "market": _market_norm(market), "items": items, "count": len(items)}, "/api/watchlist-edit")

    @app.post("/api/watchlist-edit/save")
    def watchlist_edit_save(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return _safe_payload(lambda: _save_edit_rows("watchlist", payload), "/api/watchlist-edit/save")

    @app.get("/api/company-analysis")
    def company(market: str = Query("all"), limit: int = Query(500), q: str = Query("")) -> dict[str, Any]:
        return _safe_payload(lambda: _company_payload(market, limit, q), "/api/company-analysis")

    @app.get("/api/data/audit")
    def audit() -> dict[str, Any]:
        return _safe_payload(_audit_payload, "/api/data/audit")

    @app.get("/api/health/github")
    def github() -> dict[str, Any]:
        return _safe_payload(_github_payload, "/api/health/github")

    @app.get("/api/validation/dashboard")
    def validation_dashboard(market: str = Query("kr")) -> dict[str, Any]:
        return _safe_payload(lambda: _validation_dashboard_payload(market), "/api/validation/dashboard")

    @app.post("/api/validation/recommendations/snapshot")
    def recommendation_validation_snapshot(
        market: str = Query("kr"),
        mode: str = Query("balanced"),
        horizon: str = Query("swing"),
        limit: int = Query(5),
        snapshotDate: str = Query(""),
    ) -> dict[str, Any]:
        def payload() -> dict[str, Any]:
            from app.services import signal_ledger as sl

            rec = _recommendations_payload(market, mode, horizon, 0, max(1, min(limit, 50)), False)
            return sl.record_recommendation_snapshots(
                rec.get("items", [])[: max(1, min(limit, 50))],
                snapshot_date=snapshotDate or None,
                source="/api/final/recommendations",
            )
        return _safe_payload(payload, "/api/validation/recommendations/snapshot")

    @app.get("/api/validation/recommendations")
    def recommendation_validation(
        market: str = Query("all"),
        mode: str = Query("all"),
        horizon: str = Query("all"),
        limit: int = Query(50, ge=1, le=200),
    ) -> dict[str, Any]:
        def payload() -> dict[str, Any]:
            from app.services import signal_ledger as sl

            return sl.validate_recommendation_snapshots(
                market=_market_norm(market),
                mode=_mode_norm(mode) if mode != "all" else "all",
                horizon=_horizon_norm(horizon) if horizon != "all" else "all",
                limit=limit,
                max_rows=runtime_limits.validation_max_rows(),
                limit_max_allowed=200,
            )
        return _safe_payload(payload, "/api/validation/recommendations")

    @app.get("/api/validation/recommendations/summary")
    def recommendation_validation_summary(
        market: str = Query("all"),
        mode: str = Query("all"),
        horizon: str = Query("all"),
        max_rows: int = Query(500, ge=1, le=5000),
    ) -> dict[str, Any]:
        def payload() -> dict[str, Any]:
            from app.services import signal_ledger as sl

            return sl.recommendation_validation_summary(
                market=_market_norm(market),
                mode=_mode_norm(mode) if mode != "all" else "all",
                horizon=_horizon_norm(horizon) if horizon != "all" else "all",
                max_rows=max_rows,
            )
        return _safe_payload(payload, "/api/validation/recommendations/summary")

    @app.get("/api/validation/recommendations/by-signal")
    def recommendation_validation_by_signal(
        market: str = Query("all"),
        mode: str = Query("all"),
        horizon: str = Query("all"),
        max_rows: int = Query(500, ge=1, le=5000),
    ) -> dict[str, Any]:
        def payload() -> dict[str, Any]:
            from app.services import signal_ledger as sl

            return sl.recommendation_validation_by_signal(
                market=_market_norm(market),
                mode=_mode_norm(mode) if mode != "all" else "all",
                horizon=_horizon_norm(horizon) if horizon != "all" else "all",
                max_rows=max_rows,
            )
        return _safe_payload(payload, "/api/validation/recommendations/by-signal")

    @app.get("/api/risk/sector-exposure")
    def sector_exposure(market: str = Query("kr")) -> dict[str, Any]:
        return _safe_payload(lambda: _sector_exposure_payload(market), "/api/risk/sector-exposure")

    @app.get("/api/risk/benchmark")
    def benchmark(market: str = Query("kr")) -> dict[str, Any]:
        return _safe_payload(lambda: _benchmark_comparison_payload(market), "/api/risk/benchmark")

    @app.get("/api/chart/index/{index_symbol}")
    def chart_index(index_symbol: str, market: str = Query("kr"), limit: int = Query(260)) -> dict[str, Any]:
        return _safe_payload(lambda: _index_chart_payload(index_symbol, market, limit), "/api/chart/index")

    @app.get("/api/portfolio/nav")
    def portfolio_nav(limit: int = Query(120), authorization: str | None = Header(default=None)) -> dict[str, Any]:
        # 포트폴리오 누적수익률은 실제 계좌 데이터다 — 로그인(OAuth) 없이
        # 누구나 열람 가능했던 문제를 막기 위해 서명된 사용자 토큰을 요구한다.
        # main.py에서 이미 로드된 모듈을 지연 import — 순환 import 방지.
        from app.main import _verify_user_token, _extract_bearer_token
        token = _extract_bearer_token(authorization)
        if not _verify_user_token(token):
            return {"status": "LOGIN_REQUIRED", "items": [], "count": 0,
                    "message": "로그인 후 본인 포트폴리오 추이를 확인할 수 있습니다."}
        return _safe_payload(lambda: _portfolio_nav_payload(limit), "/api/portfolio/nav")

    @app.get("/api/risk/correlation")
    def correlation(market: str = Query("kr"), days: int = Query(60)) -> dict[str, Any]:
        return _safe_payload(lambda: _correlation_payload(market, days), "/api/risk/correlation")

    @app.get("/api/journal")
    def journal_get(market: str = Query("all")) -> dict[str, Any]:
        return _safe_payload(lambda: _journal_payload(market), "/api/journal")

    @app.post("/api/journal/add")
    def journal_add(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return _safe_payload(lambda: _journal_add_payload(payload), "/api/journal/add")

    @app.patch("/api/journal/{entry_id}")
    def journal_update(entry_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return _safe_payload(lambda: _journal_update_payload(entry_id, payload), "/api/journal/update")

    @app.delete("/api/journal/{entry_id}")
    def journal_delete(entry_id: str) -> dict[str, Any]:
        return _safe_payload(lambda: _journal_delete_payload(entry_id), "/api/journal/delete")

    @app.get("/api/home/summary")
    def home_summary(
        market: str = Query("kr"),
        limit: int = Query(12),
    ) -> dict[str, Any]:
        return _safe_payload(lambda: _home_summary_payload(market, limit), "/api/home/summary")

    @app.get("/api/final/recommendations")
    def recommendations(
        market: str = Query("kr"),
        mode: str = Query("balanced"),
        horizon: str = Query("swing"),
        cash: float = Query(0),
        limit: int = Query(20, ge=1, le=50),
        watchOnly: bool = Query(False),
    ) -> dict[str, Any]:
        return _safe_payload(lambda: _recommendations_payload(market, mode, horizon, cash, limit, watchOnly), "/api/final/recommendations")

    @app.get("/api/v1/candidates")
    def candidates(
        market: str = Query("kr"),
        strategy: str = Query("balanced"),
        term: str = Query("swing"),
        cash: float = Query(0),
        limit: int = Query(20, ge=1, le=50),
        watchOnly: bool = Query(False),
    ) -> dict[str, Any]:
        return _safe_payload(lambda: _recommendations_payload(market, strategy, term, cash, limit, watchOnly), "/api/v1/candidates")

    @app.get("/api/reports/premarket")
    def premarket(market: str = Query("kr"), mode: str = Query("balanced"), horizon: str = Query("swing"), limit: int = Query(300)) -> dict[str, Any]:
        payload = _safe_payload(lambda: _recommendations_payload(market, mode, horizon, 0, limit, False), "/api/reports/premarket")
        payload["reportType"] = "premarket"
        return payload

    @app.get("/api/reports/intraday")
    def intraday(market: str = Query("kr"), mode: str = Query("balanced"), horizon: str = Query("swing"), limit: int = Query(300)) -> dict[str, Any]:
        return _safe_payload(lambda: _intraday_payload(market, mode, horizon, limit), "/api/reports/intraday")

    @app.get("/api/predictions/table")
    def predictions(market: str = Query("all"), mode: str = Query("balanced"), horizon: str = Query("swing"), limit: int = Query(300)) -> dict[str, Any]:
        return _safe_payload(lambda: _recommendations_payload(market, mode, horizon, 0, limit, False), "/api/predictions/table")

    @app.get("/api/virtual/ledger")
    def virtual_ledger(market: str = Query("all"), mode: str = Query("all"), horizon: str = Query("all"), limit: int = Query(300)) -> dict[str, Any]:
        def payload() -> dict[str, Any]:
            rows = _normalize_ledger_due_dates(_read_csv(_ledger_path(), 100000))
            market_key = _market_norm(market)
            mode_key = _mode_norm(mode) if mode != "all" else "all"
            horizon_key = _horizon_norm(horizon) if horizon != "all" else "all"
            filtered: list[dict[str, Any]] = []
            for row in rows:
                if market_key != "all" and str(row.get("market")) != market_key:
                    continue
                if mode_key != "all" and str(row.get("mode")) != mode_key:
                    continue
                if horizon_key != "all" and str(row.get("horizon")) != horizon_key:
                    continue
                filtered.append(row)
            return {"status": "OK", "count": len(filtered[:limit]), "totalCount": len(filtered), "items": filtered[:limit]}
        return _safe_payload(payload, "/api/virtual/ledger")

    @app.get("/api/virtual/validation")
    def virtual_validation(market: str = Query("all"), mode: str = Query("all"), horizon: str = Query("all"), limit: int = Query(300)) -> dict[str, Any]:
        def payload() -> dict[str, Any]:
            result = _validate_virtual_ledger()
            market_key = _market_norm(market)
            mode_key = _mode_norm(mode) if mode != "all" else "all"
            horizon_key = _horizon_norm(horizon) if horizon != "all" else "all"
            filtered: list[dict[str, Any]] = []
            for row in result.get("items", []):
                if market_key != "all" and str(row.get("market")) != market_key:
                    continue
                if mode_key != "all" and str(row.get("mode")) != mode_key:
                    continue
                if horizon_key != "all" and str(row.get("horizon")) != horizon_key:
                    continue
                filtered.append(row)
            pending_count = sum(1 for row in filtered if row.get("result") == "PENDING")
            return {**result, "count": len(filtered[:limit]), "totalCount": len(filtered), "pendingCount": pending_count, "items": filtered[:limit]}
        return _safe_payload(payload, "/api/virtual/validation")
