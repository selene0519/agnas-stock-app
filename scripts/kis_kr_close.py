"""Collect KIS KRX daily bars and hydrate private CI files from durable storage."""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

if __package__:
    from .kr_close_paths import KIS_CLOSE_SOURCE
    from .refresh_kr_close_ohlcv import OHLCV_DIR, REPO, _read_csv, _target_universe, _write_csv
    from .strategy_observation_candidates import completed_session
else:
    from kr_close_paths import KIS_CLOSE_SOURCE
    from refresh_kr_close_ohlcv import OHLCV_DIR, REPO, _read_csv, _target_universe, _write_csv
    from strategy_observation_candidates import completed_session

SOURCE = KIS_CLOSE_SOURCE
FIELDS = ("open", "high", "low", "close", "volume", "tradingValue")
COLUMNS = ("date", "market", "symbol", *FIELDS, "source")
SYMBOL = re.compile(r"[0-9]{6}")
KIS_FIELDS = ("stck_oprc", "stck_hgpr", "stck_lwpr", "stck_clpr", "acml_vol", "acml_tr_pbmn")


def store_request(method: str, **kwargs) -> dict:
    base = os.environ.get("MONE_BACKEND_URL", "https://agnas-stock-app.onrender.com").rstrip("/")
    secret = os.environ.get("MONE_ADMIN_SECRET", "").strip()
    if not base.startswith("https://") or not secret:
        raise RuntimeError("Private close store credentials unavailable")
    try:
        res = requests.request(
            method, f"{base}/api/admin/kr-close-bars",
            headers={"x-admin-secret": secret}, timeout=(10, 40), allow_redirects=False, **kwargs,
        )
        if res.status_code != 200:
            raise RuntimeError(f"Private close store HTTP {res.status_code}")
        return res.json()
    except (requests.RequestException, ValueError):
        raise RuntimeError("Private close store could not be reached") from None


def latest_stored_session(session: str) -> dict:
    before = (date.fromisoformat(session) + timedelta(days=1)).isoformat()
    attempts = 20 if os.environ.get("GITHUB_EVENT_NAME") == "push" and os.environ.get("MONE_ADMIN_SECRET") else 2
    for attempt in range(attempts):
        try:
            return store_request("GET", params={"before": before, "limit": 1})
        except RuntimeError:
            if attempt == attempts - 1:
                raise
            if attempt == 0:
                print("Waiting for the private close store.", flush=True)
            time.sleep(15)


class KISDaily:
    def __init__(self, session: requests.Session):
        self.http = session
        key = (os.environ.get("KIS_APP_KEY") or os.environ.get("KIS_APPKEY") or "").strip()
        secret = (os.environ.get("KIS_APP_SECRET") or os.environ.get("KIS_APP_SECRET_KEY")
                  or os.environ.get("KIS_SECRET") or "").strip()
        if not key or not secret:
            raise RuntimeError("KIS close collector credentials unavailable")
        mock = os.environ.get("KIS_IS_MOCK", "").lower() in {"true", "1", "yes", "mock", "모의"}
        self.base = ("https://openapivts.koreainvestment.com:29443" if mock
                     else "https://openapi.koreainvestment.com:9443")
        try:
            res = self.http.post(
                f"{self.base}/oauth2/tokenP", timeout=(5, 10),
                json={"grant_type": "client_credentials", "appkey": key, "appsecret": secret},
                allow_redirects=False,
            )
            token = res.json().get("access_token") if res.status_code == 200 else None
        except (requests.RequestException, ValueError):
            token = None
        if not token:
            raise RuntimeError("KIS close collector authentication failed")
        self.headers = {"authorization": f"Bearer {token}", "appkey": key, "appsecret": secret,
                        "tr_id": "FHKST03010100", "custtype": "P"}
        self.next_request = 0.0

    def fetch(self, symbol: str, session: str) -> list[int] | None:
        day = session.replace("-", "")
        time.sleep(max(self.next_request - time.monotonic(), 0))
        self.next_request = time.monotonic() + 1.05
        try:
            res = self.http.get(
                f"{self.base}/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
                headers=self.headers, timeout=(4, 6), allow_redirects=False,
                params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol,
                        "FID_INPUT_DATE_1": day, "FID_INPUT_DATE_2": day,
                        "FID_PERIOD_DIV_CODE": "D", "FID_ORG_ADJ_PRC": "1"},
            )
            if res.status_code != 200:
                return None
            result = res.json()
            if result.get("rt_cd") != "0":
                return None
            for row in result.get("output2") or []:
                if row.get("stck_bsop_date") != day:
                    continue
                values = [int(row[field]) for field in KIS_FIELDS]
                opening, high, low, close, volume, turnover = values
                if 0 < low <= min(opening, close) <= max(opening, close) <= high and min(volume, turnover) >= 0:
                    return values
        except (requests.RequestException, ValueError, TypeError, KeyError):
            pass
        return None


def collect(session: str) -> None:
    now = datetime.now(ZoneInfo("Asia/Seoul"))
    if now.date().isoformat() == session and now.hour < 20:
        print("KIS close collection waits until 20:00 KST for the current session.")
        return
    targets = _target_universe(limit=None)
    if not targets:
        raise RuntimeError("KIS close collection has no target universe")
    current = latest_stored_session(session)
    stored = next((set(batch["bars"]) for batch in current["batches"] if batch["session"] == session), set())
    pending = [row["symbol"] for row in targets if row["symbol"] not in stored]
    if pending:
        with requests.Session() as http:
            client = KISDaily(http)
            batch = {}
            for symbol in pending:
                values = client.fetch(symbol, session)
                if values is not None:
                    batch[symbol] = values
                if len(batch) >= 100:
                    store_request("POST", json={"session": session, "bars": batch})
                    stored.update(batch)
                    batch.clear()
            if batch:
                store_request("POST", json={"session": session, "bars": batch})
                stored.update(batch)
            retry = [symbol for symbol in pending if symbol not in stored][:60]
            recovered = {symbol: values for symbol in retry if (values := client.fetch(symbol, session)) is not None}
            if recovered:
                store_request("POST", json={"session": session, "bars": recovered})
                stored.update(recovered)
    covered = sum(item["symbol"] in stored for item in targets)
    held_missing = sum(item["priority"] == 0 and item["symbol"] not in stored for item in targets)
    print(f"KIS KRX {session}: {covered}/{len(targets)} collected, holdings missing {held_missing}.")
    if not covered:
        raise RuntimeError("No exact-session KIS close bars")
    if covered / len(targets) < .95 or held_missing:
        print("::warning::KIS close collection below its coverage target")


def load_batches(session: str):
    lower = (date.fromisoformat(session) - timedelta(days=400)).isoformat()
    before = (date.fromisoformat(session) + timedelta(days=1)).isoformat()
    while before > lower:
        payload = store_request("GET", params={"before": before})
        batches = payload["batches"]
        for batch in batches:
            if batch["session"] >= lower:
                yield batch
        if len(batches) < 10:
            break
        next_before = batches[-1]["session"]
        if next_before >= before:
            raise RuntimeError("Close store returned an invalid page")
        before = next_before


def _legacy_history(path: Path, cutoff: str):
    for row in _read_csv(path):
        day = str(row.get("date") or row.get("Date") or "")[:10]
        if day and day < cutoff:
            yield {"date": day, "source": row.get("source", ""),
                   **{key: row.get(key) or row.get(key.title()) or "" for key in FIELDS}}


def hydrate(session: str, private: Path) -> str:
    per_symbol = defaultdict(dict)
    cutoff = session
    try:
        for batch in load_batches(session):
            day = batch["session"]
            cutoff = min(cutoff, day)
            for symbol, values in batch["bars"].items():
                if SYMBOL.fullmatch(symbol):
                    per_symbol[symbol][day] = {"date": day, "source": SOURCE, **dict(zip(FIELDS, values, strict=True))}
    except (RuntimeError, KeyError, ValueError):
        # A partial download must not be used to settle positions.
        per_symbol.clear()
        status_path = REPO / "reports" / "kr_close_ohlcv_refresh_status.json"
        try:
            last_start = json.loads(status_path.read_text(encoding="utf-8")).get("firstKisSession")
            cutoff = min(session, date.fromisoformat(last_start).isoformat())
        except (OSError, ValueError, TypeError):
            cutoff = session
        print("::warning::Private KIS close store unavailable. Latest KR session remains data pending.")

    for public in OHLCV_DIR.glob("kr_??????_daily.csv"):
        symbol = public.name.removeprefix("kr_").removesuffix("_daily.csv")
        if SYMBOL.fullmatch(symbol):
            per_symbol[symbol].update({row["date"]: row for row in _legacy_history(public, cutoff)})
    for symbol, series in per_symbol.items():
        rows = [{**row, "market": "kr", "symbol": symbol} for _, row in sorted(series.items())]
        _write_csv(private / f"kr_{symbol}_daily.csv", rows, COLUMNS)
    exact = sum(series.get(session, {}).get("source") == SOURCE for series in per_symbol.values())
    print(f"Private KR close cache for {session}: {exact} KIS KRX bars.")
    return cutoff


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("collect", "hydrate"))
    args = parser.parse_args()
    basis = completed_session("kr", datetime.now(timezone.utc))
    if not basis:
        raise RuntimeError("No completed KRX session")
    if args.command == "collect":
        collect(basis)
        return
    runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve()
    if runner_temp.is_relative_to(REPO):
        raise RuntimeError("Private close cache must be outside the repository")
    private = Path(tempfile.mkdtemp(prefix="mone-kr-close-", dir=runner_temp))
    first_kis_session = hydrate(basis, private)
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as env:
        env.write(f"MONE_PRIVATE_KR_OHLCV_DIR={private}\n")
        env.write(f"MONE_PRIVATE_KR_SESSION={basis}\n")
        env.write(f"MONE_PRIVATE_KR_START={first_kis_session}\n")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
