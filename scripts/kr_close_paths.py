"""Select the ephemeral KR stock history for CI readers."""
import os
import re
from datetime import date
from functools import lru_cache
from pathlib import Path

_STOCK_FILE = re.compile(r"kr_[0-9]{6}_daily\.csv")
KIS_CLOSE_SOURCE = "KIS_KRX_CLOSE"


def private_dir() -> Path | None:
    value = os.environ.get("MONE_PRIVATE_KR_OHLCV_DIR")
    return Path(value) if value else None


def close_path(path: Path) -> Path:
    private = private_dir()
    return private / path.name if private and _STOCK_FILE.fullmatch(path.name) else path


def kr_close_files(public_dir: Path) -> list[Path]:
    private = private_dir()
    paths = sorted(public_dir.glob("kr_*_daily.csv"))
    if private is None:
        return paths
    return sorted(
        [p for p in paths if not _STOCK_FILE.fullmatch(p.name)]
        + list(private.glob("kr_*_daily.csv"))
    )


@lru_cache(maxsize=8)
def _kr_sessions(year: int) -> tuple[str, ...]:
    import pandas_market_calendars as calendars

    days = calendars.get_calendar("XKRX").valid_days(f"{year}-01-01", f"{year}-12-31")
    return tuple(day.date().isoformat() for day in days)


def private_window_has_gaps(start: str, end: str, observed: set[str]) -> bool:
    cutover = os.environ.get("MONE_PRIVATE_KR_START")
    if not cutover or end < cutover:
        return False
    first = max(start, cutover)
    if first > end:
        return False
    first_year, last_year = date.fromisoformat(first).year, date.fromisoformat(end).year
    return any(first <= day <= end and day not in observed
               for year in range(first_year, last_year + 1) for day in _kr_sessions(year))
