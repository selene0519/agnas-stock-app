from __future__ import annotations

import csv
import json
import math
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

REPO = Path(__file__).resolve().parents[1]
STOCKAPP = REPO / "data" / "stockapp"
OHLCV_DIR = REPO / "data" / "market" / "ohlcv"
REPORTS = REPO / "reports"
TARGET_DATE = os.environ.get("MONE_CLOSE_DATE") or datetime.now().strftime("%Y-%m-%d")
TARGET_YYYYMMDD = TARGET_DATE.replace("-", "")


def _ensure_pkg(package: str, import_name: str | None = None) -> bool:
    import_name = import_name or package
    try:
        __import__(import_name)
        return True
    except Exception:
        pass
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", package])
        __import__(import_name)
        return True
    except Exception as exc:
        print(f"[WARN] cannot install/import {package}: {exc}")
        return False


def _read_csv(path: Path) -> list[dict]:
    if not path.exists() or path.stat().st_size == 0:
        return []
    for enc in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
        try:
            with path.open("r", encoding=enc, newline="") as f:
                return [dict(row) for row in csv.DictReader(f)]
        except Exception:
            continue
    return []


def _write_csv(path: Path, rows: list[dict], fieldnames: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fieldnames})


def _norm_kr_symbol(value: object) -> str:
    raw = re.sub(r"\D", "", str(value or ""))
    return raw.zfill(6)[-6:] if raw else ""


def _num(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).replace(",", "").replace("₩", "").strip()
    if text in {"", "-", "None", "nan", "NaN"}:
        return None
    try:
        return float(text)
    except Exception:
        return None


def _target_universe(limit: int | None = 200) -> list[dict]:
    """Return the prioritized recommendation universe for close-price refresh.

    The prior collector only refreshed holdings, watchlists and yesterday's
    recommendations.  Newly discovered liquid/core names therefore never got
    enough OHLCV history to enter the scanner.  Candidate-universe rows are now
    first-class targets; holdings retain the highest priority.
    """
    paths = [
        (REPO / "holdings_kr.csv", 0),
        (REPO / "data" / "holdings_kr.csv", 0),
        # 브로커 자동수집 원장(KIS/토스)도 포함해야 보유 ETF처럼 추천 유니버스 밖
        # 종목의 종가가 매일 갱신된다. 예전엔 빠져 있어 보유 ETF OHLCV가 특정
        # 날짜(예: 6/30)에 얼어붙어 앱 보유·NAV가 옛 가격으로 고정됐다.
        (REPO / "data" / "kis_2_holdings_kr.csv", 0),
        (REPO / "data" / "kis_holdings_kr.csv", 0),
        (REPO / "data" / "toss_holdings_kr.csv", 0),
        (REPO / "watchlist_kr.csv", 1),
        (REPO / "data" / "watchlist_kr.csv", 1),
        (REPO / "candidate_universe_kr.csv", 2),
    ]
    paths.extend((path, 3) for path in sorted(REPORTS.glob("mone_v36_final_recommendations_kr_*.csv")))
    keyed: dict[str, dict] = {}
    for path, base_priority in paths:
        for row in _read_csv(path):
            sym = _norm_kr_symbol(row.get("symbol") or row.get("ticker") or row.get("code") or row.get("종목코드"))
            if not sym:
                continue
            name = str(row.get("name") or row.get("companyName") or row.get("종목명") or sym).strip()
            row_type = str(row.get("type") or "").strip().lower()
            priority = base_priority + (2 if row_type == "discovery" else 0)
            item = keyed.setdefault(sym, {"market": "kr", "symbol": sym, "name": name, "sources": set(), "priority": priority})
            if name and item.get("name") == sym:
                item["name"] = name
            existing_priority = item.get("priority")
            item["priority"] = min(
                int(existing_priority) if existing_priority is not None else priority,
                priority,
            )
            item["sources"].add(path.name)
    out = []
    for item in keyed.values():
        item["sources"] = "|".join(sorted(item["sources"]))
        out.append(item)
    return sorted(
        out,
        key=lambda row: (int(row["priority"]) if row.get("priority") is not None else 99, row["symbol"]),
    )[:limit]


def _existing_rows(symbol: str) -> list[dict]:
    path = OHLCV_DIR / f"kr_{symbol}_daily.csv"
    rows = _read_csv(path)
    if not rows:
        alt = REPORTS / f"kr_{symbol}_daily.csv"
        rows = _read_csv(alt)
    return rows


def _fetch_fdr(symbol: str, start: str, end: str) -> dict | None:
    if not _ensure_pkg("finance-datareader", "FinanceDataReader"):
        return None
    try:
        import FinanceDataReader as fdr  # type: ignore
        df = fdr.DataReader(symbol, start, end)
        if df is None or df.empty:
            return None
        df = df.reset_index()
        row = df.iloc[-1].to_dict()
        date_value = row.get("Date") or row.get("date")
        date_text = str(date_value)[:10]
        if date_text != TARGET_DATE:
            return None
        return {
            "date": date_text,
            "market": "kr",
            "symbol": symbol,
            "open": row.get("Open", ""),
            "high": row.get("High", ""),
            "low": row.get("Low", ""),
            "close": row.get("Close", ""),
            "volume": row.get("Volume", ""),
            "tradingValue": row.get("TradingValue", ""),
            "source": "FinanceDataReader",
            "updatedAt": datetime.now().isoformat(timespec="seconds"),
        }
    except Exception as exc:
        print(f"[WARN] FDR {symbol} failed: {exc}")
        return None


def _fetch_pykrx(symbol: str) -> dict | None:
    if not _ensure_pkg("pykrx"):
        return None
    try:
        from pykrx import stock  # type: ignore
        df = stock.get_market_ohlcv_by_date(TARGET_YYYYMMDD, TARGET_YYYYMMDD, symbol)
        if df is None or df.empty or str(df.index[-1])[:10] != TARGET_DATE:
            return None
        row = df.iloc[-1].to_dict()
        return {
            "date": TARGET_DATE,
            "market": "kr",
            "symbol": symbol,
            "open": row.get("시가", ""),
            "high": row.get("고가", ""),
            "low": row.get("저가", ""),
            "close": row.get("종가", ""),
            "volume": row.get("거래량", ""),
            "tradingValue": row.get("거래대금", ""),
            "source": "pykrx",
            "updatedAt": datetime.now().isoformat(timespec="seconds"),
        }
    except Exception as exc:
        print(f"[WARN] pykrx {symbol} failed: {exc}")
        return None


def _valid_daily_bar(row: dict | None) -> bool:
    if not row or row.get("date") != TARGET_DATE:
        return False
    values = [_num(row.get(key)) for key in ("open", "high", "low", "close")]
    if not all(value is not None and math.isfinite(value) and value > 0 for value in values):
        return False
    opening, high, low, close = values
    return low <= min(opening, close) <= max(opening, close) <= high


def _fetch_market_close() -> dict[str, dict]:
    if not _ensure_pkg("pykrx"):
        return {}
    try:
        from pykrx import stock  # type: ignore
        frame = stock.get_market_ohlcv_by_ticker(TARGET_YYYYMMDD, market="ALL", alternative=False)
        rows = {}
        for ticker, row in frame.iterrows():
            symbol = _norm_kr_symbol(ticker)
            bar = {"date": TARGET_DATE, "symbol": symbol, "market": "kr",
                   "open": row.get("시가"), "high": row.get("고가"), "low": row.get("저가"), "close": row.get("종가"),
                   "volume": row.get("거래량", ""), "tradingValue": row.get("거래대금", ""),
                   "source": "pykrx_bulk", "updatedAt": datetime.now().isoformat(timespec="seconds")}
            if symbol and _valid_daily_bar(bar):
                rows[symbol] = bar
        return rows
    except Exception as exc:
        print(f"[WARN] KRX market close snapshot unavailable: {type(exc).__name__}")
        return {}


def _merge_daily(symbol: str, new_row: dict) -> None:
    path = OHLCV_DIR / f"kr_{symbol}_daily.csv"
    rows = _existing_rows(symbol)
    keyed = {str(r.get("date") or r.get("Date") or "")[:10]: r for r in rows if str(r.get("date") or r.get("Date") or "")}
    keyed[TARGET_DATE] = new_row
    fieldnames = ["date", "market", "symbol", "open", "high", "low", "close", "volume", "tradingValue", "source", "updatedAt"]
    normalized = []
    for key in sorted(keyed):
        row = keyed[key]
        normalized.append({
            "date": str(row.get("date") or row.get("Date") or key)[:10],
            "market": "kr",
            "symbol": symbol,
            "open": row.get("open") or row.get("Open") or row.get("시가") or "",
            "high": row.get("high") or row.get("High") or row.get("고가") or "",
            "low": row.get("low") or row.get("Low") or row.get("저가") or "",
            "close": row.get("close") or row.get("Close") or row.get("종가") or "",
            "volume": row.get("volume") or row.get("Volume") or row.get("거래량") or "",
            "tradingValue": row.get("tradingValue") or row.get("거래대금") or "",
            "source": row.get("source") or row.get("Source") or "existing",
            "updatedAt": row.get("updatedAt") or "",
        })
    _write_csv(path, normalized, fieldnames)


def main() -> None:
    # A scheduled weekend run is a clean market-closed skip, not data damage.
    try:
        target_day = datetime.strptime(TARGET_DATE, "%Y-%m-%d")
    except ValueError:
        target_day = datetime.now()
    last_completed = None
    if target_day.weekday() < 5:
        if __package__:
            from .strategy_observation_candidates import completed_session
        else:
            from strategy_observation_candidates import completed_session
        last_completed = completed_session("kr", datetime.now(timezone.utc))
    if target_day.weekday() >= 5 or not last_completed or TARGET_DATE > last_completed:
        REPORTS.mkdir(parents=True, exist_ok=True)
        _write_csv(
            REPORTS / "kr_close_ohlcv_coverage_audit.csv",
            [],
            ["market", "symbol", "name", "sources", "date", "status", "dataStatus", "missingReason", "ohlcvSource"],
        )
        status = {
            "status": "SKIP",
            "market": "kr",
            "date": TARGET_DATE,
            "reason": "SKIPPED_MARKET_CLOSED" if target_day.weekday() >= 5 else "NO_COMPLETED_TARGET_SESSION",
            "targetCount": 0,
            "successCount": 0,
            "failedCount": 0,
            "workers": 0,
            "message": "KR market is closed; existing OHLCV was preserved.",
            "updatedAt": datetime.now().isoformat(timespec="seconds"),
        }
        (REPORTS / "kr_close_ohlcv_refresh_status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return
    REPORTS.mkdir(parents=True, exist_ok=True)
    OHLCV_DIR.mkdir(parents=True, exist_ok=True)
    limit = max(0, int(os.environ.get("MONE_KR_CLOSE_OHLCV_LIMIT", "250")))
    workers = max(1, min(int(os.environ.get("MONE_KR_CLOSE_OHLCV_WORKERS", "6")), 12))
    targets = _target_universe(limit=None)
    bulk_configured = bool(os.environ.get("KRX_ID") and os.environ.get("KRX_PW"))
    bulk = _fetch_market_close() if bulk_configured else {}
    rows = []
    pending = []
    for target in targets:
        row = bulk.get(target["symbol"])
        if not row:
            pending.append(target)
            continue
        _merge_daily(target["symbol"], row)
        rows.append({**target, "date": TARGET_DATE, "status": "OK", "dataStatus": "NORMAL", "ohlcvSource": row["source"]})
    bulk_count = len(rows)

    def process_target(target: dict) -> dict:
        symbol = target["symbol"]
        fetched = _fetch_fdr(symbol, TARGET_DATE, TARGET_DATE)
        if not _valid_daily_bar(fetched):
            fetched = _fetch_pykrx(symbol)
        if _valid_daily_bar(fetched):
            _merge_daily(symbol, fetched)
            return {**target, "date": TARGET_DATE, "status": "OK", "dataStatus": "NORMAL", "missingReason": "", "ohlcvSource": fetched.get("source")}
        return {**target, "date": TARGET_DATE, "status": "NO_DATA", "dataStatus": "DATA_PENDING", "missingReason": "close_ohlcv_not_collected", "ohlcvSource": ""}

    fallback = pending[:limit]
    if fallback:
        _ensure_pkg("finance-datareader", "FinanceDataReader")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            rows.extend(future.result() for future in as_completed([pool.submit(process_target, target) for target in fallback]))
    failed = sum(row["status"] == "NO_DATA" for row in rows)
    success = len(rows) - failed
    for target in pending[limit:]:
        rows.append({**target, "date": TARGET_DATE, "status": "DEFERRED", "dataStatus": "DATA_PENDING",
                     "missingReason": "fallback_request_budget", "ohlcvSource": ""})

    rows.sort(key=lambda row: row.get("symbol", ""))
    _write_csv(REPORTS / "kr_close_ohlcv_coverage_audit.csv", rows, ["market", "symbol", "name", "sources", "date", "status", "dataStatus", "missingReason", "ohlcvSource"])
    status = {
        "status": "OK" if success == len(targets) and targets else "PARTIAL" if success else "NO_DATA",
        "market": "kr",
        "date": TARGET_DATE,
        "targetCount": len(targets),
        "successCount": success,
        "failedCount": failed,
        "bulkSuccessCount": bulk_count,
        "bulkStatus": "OK" if bulk else "NO_DATA" if bulk_configured else "KRX_CREDENTIALS_MISSING",
        "fallbackTargetCount": len(fallback),
        "fallbackDeferredCount": max(0, len(pending) - len(fallback)),
        "workers": workers,
        "message": "KR close OHLCV collected" if success else "오늘 국장 장마감 OHLCV 원본 없음 또는 수집 실패",
        "updatedAt": datetime.now().isoformat(timespec="seconds"),
    }
    (REPORTS / "kr_close_ohlcv_refresh_status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(status, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
