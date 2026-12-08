"""
사용자별 보유종목/관심종목 영구 저장소.
DATABASE_URL 환경변수 있으면 → PostgreSQL (Supabase)
없으면                       → SQLite (로컬 개발/폴백)
"""
from __future__ import annotations

import os
import json
import math
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

# ── 동시성 보호 ───────────────────────────────────────────────────────
# save_holdings는 해당 user의 보유종목을 DELETE 후 INSERT로 통째로 교체한다.
# 같은 uid에 대해 KIS 동기화와 일반 CRUD가 동시에 들어오면 한쪽이 사라질 수 있어
# user_id 단위로 직렬화한다 (payload가 kr/us를 섞어 보낼 수 있어 market은 키에서 제외).
_HOLDINGS_LOCKS: dict[str, threading.Lock] = {}
_HOLDINGS_LOCKS_GUARD = threading.Lock()
_JOURNAL_LOCKS: dict[str, threading.Lock] = {}
_JOURNAL_LOCKS_GUARD = threading.Lock()
_SQLITE_JOURNAL_LOCK = threading.RLock()


def holdings_lock(user_id: str) -> threading.Lock:
    with _HOLDINGS_LOCKS_GUARD:
        lock = _HOLDINGS_LOCKS.get(user_id)
        if lock is None:
            lock = threading.Lock()
            _HOLDINGS_LOCKS[user_id] = lock
        return lock


def journal_lock(user_id: str) -> threading.Lock:
    with _JOURNAL_LOCKS_GUARD:
        lock = _JOURNAL_LOCKS.get(user_id)
        if lock is None:
            lock = threading.Lock()
            _JOURNAL_LOCKS[user_id] = lock
        return lock


# ── 백엔드 감지 ───────────────────────────────────────────────────────

def _database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    # Render provides postgres:// but psycopg2 requires postgresql://
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url


def _resolve_ipv4_dsn(url: str) -> str:
    """Replace hostname with IPv4 address to avoid IPv6-only hosts on Render."""
    import socket, urllib.parse
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if not host or host.replace(".", "").isdigit():
            return url  # already IP or empty
        infos = socket.getaddrinfo(host, parsed.port or 5432, socket.AF_INET, socket.SOCK_STREAM)
        if infos:
            ipv4 = infos[0][4][0]
            # rebuild URL replacing hostname with ipv4
            netloc = parsed.netloc.replace(host, ipv4)
            return urllib.parse.urlunparse(parsed._replace(netloc=netloc))
    except Exception:
        pass
    return url

def _use_postgres() -> bool:
    return bool(_database_url())


# ══════════════════════════════════════════════════════════════════════
# PostgreSQL 백엔드 (psycopg2)
# ══════════════════════════════════════════════════════════════════════

_pg_pool: Any = None

def _pg_pool_get():
    global _pg_pool
    if _pg_pool is None:
        import psycopg2.pool
        url = _resolve_ipv4_dsn(_database_url())
        _pg_pool = psycopg2.pool.ThreadedConnectionPool(1, 10, dsn=url)
        _pg_init_schema()
    return _pg_pool

def _pg_conn():
    return _pg_pool_get().getconn()

def _pg_release(conn):
    try:
        _pg_pool_get().putconn(conn)
    except Exception:
        pass

def _pg_init_schema():
    conn = _pg_pool_get().getconn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
            CREATE TABLE IF NOT EXISTS user_holdings (
                user_id      TEXT NOT NULL,
                market       TEXT NOT NULL CHECK(market IN ('kr','us')),
                symbol       TEXT NOT NULL,
                name         TEXT NOT NULL DEFAULT '',
                quantity     DOUBLE PRECISION NOT NULL DEFAULT 0,
                avg_price    DOUBLE PRECISION NOT NULL DEFAULT 0,
                stop_price   DOUBLE PRECISION,
                target_price DOUBLE PRECISION,
                broker       TEXT DEFAULT 'manual',
                current_price DOUBLE PRECISION,
                eval_amount  DOUBLE PRECISION,
                profit_loss  DOUBLE PRECISION,
                profit_loss_rate DOUBLE PRECISION,
                synced_at    BIGINT,
                updated_at   BIGINT NOT NULL,
                PRIMARY KEY (user_id, market, symbol)
            );
            ALTER TABLE user_holdings ADD COLUMN IF NOT EXISTS broker TEXT DEFAULT 'manual';
            ALTER TABLE user_holdings ADD COLUMN IF NOT EXISTS current_price DOUBLE PRECISION;
            ALTER TABLE user_holdings ADD COLUMN IF NOT EXISTS eval_amount DOUBLE PRECISION;
            ALTER TABLE user_holdings ADD COLUMN IF NOT EXISTS profit_loss DOUBLE PRECISION;
            ALTER TABLE user_holdings ADD COLUMN IF NOT EXISTS profit_loss_rate DOUBLE PRECISION;
            ALTER TABLE user_holdings ADD COLUMN IF NOT EXISTS synced_at BIGINT;
            CREATE TABLE IF NOT EXISTS user_watchlist (
                user_id    TEXT NOT NULL,
                market     TEXT NOT NULL CHECK(market IN ('kr','us')),
                symbol     TEXT NOT NULL,
                name       TEXT NOT NULL DEFAULT '',
                memo       TEXT DEFAULT '',
                updated_at BIGINT NOT NULL,
                PRIMARY KEY (user_id, market, symbol)
            );
            CREATE TABLE IF NOT EXISTS user_journal (
                user_id   TEXT NOT NULL,
                id        TEXT NOT NULL,
                market    TEXT NOT NULL CHECK(market IN ('kr','us')),
                created_at TEXT NOT NULL,
                payload   JSONB NOT NULL DEFAULT '{}'::jsonb,
                PRIMARY KEY (user_id, id)
            );
            CREATE INDEX IF NOT EXISTS idx_user_journal_recent
                ON user_journal (user_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS broker_connections (
                user_id        TEXT NOT NULL,
                broker         TEXT NOT NULL,
                connected      INTEGER NOT NULL DEFAULT 1,
                connection_mode TEXT DEFAULT 'local_bridge',
                sync_status    TEXT DEFAULT 'OK',
                last_sync      DOUBLE PRECISION,
                connected_at   DOUBLE PRECISION,
                account_no_hint TEXT DEFAULT '',
                item_count     INTEGER DEFAULT 0,
                source         TEXT DEFAULT 'local_bridge',
                updated_at     BIGINT NOT NULL,
                PRIMARY KEY (user_id, broker)
            );
            -- Supabase 보안 어드바이저: public 스키마 테이블은 RLS 필수(비활성 시 anon 키만
            -- 있으면 전체 유저 데이터 노출). 백엔드는 DATABASE_URL 직결(owner 롤)로 RLS를
            -- 우회하므로 앱 동작에는 영향 없고, 공개 PostgREST(anon/authenticated) 접근만
            -- 차단된다(정책 미부여 = 기본 거부). 프론트는 Supabase에 직접 접근하지 않는다.
            -- ENABLE ROW LEVEL SECURITY는 멱등이라 매 부팅 반복 실행해도 안전하다.
            ALTER TABLE user_holdings ENABLE ROW LEVEL SECURITY;
            ALTER TABLE user_watchlist ENABLE ROW LEVEL SECURITY;
            ALTER TABLE user_journal ENABLE ROW LEVEL SECURITY;
            ALTER TABLE broker_connections ENABLE ROW LEVEL SECURITY;
            -- supabase_db.py(REST 동기화)가 쓰는 수동 생성 테이블. 같은 public
            -- 스키마라 여기서 함께 RLS를 건다(없으면 IF EXISTS로 무시). REST 접근은
            -- SUPABASE_SERVICE_KEY(service_role, RLS 우회) 사용 시 영향 없음.
            ALTER TABLE IF EXISTS holdings ENABLE ROW LEVEL SECURITY;
            ALTER TABLE IF EXISTS watchlist ENABLE ROW LEVEL SECURITY;
            CREATE SCHEMA IF NOT EXISTS mone_private;
            REVOKE ALL ON SCHEMA mone_private FROM PUBLIC;
            CREATE TABLE IF NOT EXISTS mone_private.kr_close_bars (
                session DATE PRIMARY KEY,
                bars JSONB NOT NULL
            );
            REVOKE ALL ON TABLE mone_private.kr_close_bars FROM PUBLIC;
            """)
            conn.commit()
    finally:
        _pg_pool_get().putconn(conn)

def _pg_get_holdings(uid: str, market: str) -> list[dict]:
    conn = _pg_conn()
    try:
        with conn.cursor() as cur:
            if market == "all":
                cur.execute(
                    "SELECT market,symbol,name,quantity,avg_price,stop_price,target_price,broker,current_price,eval_amount,profit_loss,profit_loss_rate,synced_at "
                    "FROM user_holdings WHERE user_id=%s ORDER BY market,symbol",
                    (uid,)
                )
            else:
                cur.execute(
                    "SELECT market,symbol,name,quantity,avg_price,stop_price,target_price,broker,current_price,eval_amount,profit_loss,profit_loss_rate,synced_at "
                    "FROM user_holdings WHERE user_id=%s AND market=%s ORDER BY symbol",
                    (uid, market)
                )
            return [_pg_holding_row(r) for r in cur.fetchall()]
    finally:
        _pg_release(conn)

def _pg_save_holdings(uid: str, items: list[dict]) -> int:
    conn = _pg_conn()
    try:
        now = int(time.time())
        markets: set[str] = {("us" if str(i.get("market","kr")).lower()=="us" else "kr") for i in items}
        with conn.cursor() as cur:
            for mk in markets:
                cur.execute("DELETE FROM user_holdings WHERE user_id=%s AND market=%s", (uid, mk))
            saved = 0
            for item in items:
                mk = "us" if str(item.get("market","kr")).lower()=="us" else "kr"
                sym = str(item.get("symbol","")).strip()
                if not sym:
                    continue
                cur.execute("""
                    INSERT INTO user_holdings
                    (user_id,market,symbol,name,quantity,avg_price,stop_price,target_price,broker,current_price,eval_amount,profit_loss,profit_loss_rate,synced_at,updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (user_id,market,symbol) DO UPDATE SET
                        name=EXCLUDED.name, quantity=EXCLUDED.quantity,
                        avg_price=EXCLUDED.avg_price, stop_price=EXCLUDED.stop_price,
                        target_price=EXCLUDED.target_price, broker=EXCLUDED.broker,
                        current_price=EXCLUDED.current_price, eval_amount=EXCLUDED.eval_amount,
                        profit_loss=EXCLUDED.profit_loss, profit_loss_rate=EXCLUDED.profit_loss_rate,
                        synced_at=EXCLUDED.synced_at, updated_at=EXCLUDED.updated_at
                """, (
                    uid, mk, sym,
                    str(item.get("name", sym)).strip(),
                    _to_float(item.get("quantity", 0)),
                    _to_float(item.get("avgPrice", 0)),
                    _opt_float(item.get("stopPrice")),
                    _opt_float(item.get("targetPrice")),
                    str(item.get("broker") or item.get("source") or "manual").strip() or "manual",
                    _to_float(item.get("currentPrice")),
                    _to_float(item.get("evalAmount") or item.get("valuation")),
                    _to_float(item.get("profitLoss")),
                    _to_float(item.get("profitLossRate")),
                    int(_to_float(item.get("syncedAt") or now) or now),
                    now,
                ))
                saved += 1
        conn.commit()
        return saved
    finally:
        _pg_release(conn)

def _pg_get_watchlist(uid: str, market: str) -> list[dict]:
    conn = _pg_conn()
    try:
        with conn.cursor() as cur:
            if market == "all":
                cur.execute(
                    "SELECT market,symbol,name,memo FROM user_watchlist "
                    "WHERE user_id=%s ORDER BY market,symbol", (uid,)
                )
            else:
                cur.execute(
                    "SELECT market,symbol,name,memo FROM user_watchlist "
                    "WHERE user_id=%s AND market=%s ORDER BY symbol", (uid, market)
                )
            return [_pg_watch_row(r) for r in cur.fetchall()]
    finally:
        _pg_release(conn)

def _pg_save_watchlist(uid: str, items: list[dict]) -> int:
    conn = _pg_conn()
    try:
        now = int(time.time())
        markets: set[str] = {("us" if str(i.get("market","kr")).lower()=="us" else "kr") for i in items}
        with conn.cursor() as cur:
            for mk in markets:
                cur.execute("DELETE FROM user_watchlist WHERE user_id=%s AND market=%s", (uid, mk))
            saved = 0
            for item in items:
                mk = "us" if str(item.get("market","kr")).lower()=="us" else "kr"
                sym = str(item.get("symbol","")).strip()
                if not sym:
                    continue
                cur.execute("""
                    INSERT INTO user_watchlist (user_id,market,symbol,name,memo,updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (user_id,market,symbol) DO UPDATE SET
                        name=EXCLUDED.name, memo=EXCLUDED.memo, updated_at=EXCLUDED.updated_at
                """, (
                    uid, mk, sym,
                    str(item.get("name", sym)).strip(),
                    str(item.get("memo", item.get("group",""))).strip(),
                    now,
                ))
                saved += 1
        conn.commit()
        return saved
    finally:
        _pg_release(conn)


def _pg_get_journal(uid: str, market: str, limit: int) -> list[dict]:
    conn = _pg_conn()
    try:
        with conn.cursor() as cur:
            if market == "all":
                cur.execute(
                    "SELECT payload FROM user_journal WHERE user_id=%s ORDER BY created_at DESC LIMIT %s",
                    (uid, limit),
                )
            else:
                cur.execute(
                    "SELECT payload FROM user_journal WHERE user_id=%s AND market=%s ORDER BY created_at DESC LIMIT %s",
                    (uid, market, limit),
                )
            return [_decode_journal_payload(row[0]) for row in cur.fetchall()]
    finally:
        conn.rollback()
        _pg_release(conn)


def _pg_add_journal(uid: str, item: dict) -> dict:
    conn = _pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO user_journal (user_id,id,market,created_at,payload) VALUES (%s,%s,%s,%s,%s::jsonb)",
                (uid, item["id"], item["market"], item["createdAt"], json.dumps(item, ensure_ascii=False)),
            )
        conn.commit()
        return item
    except Exception:
        conn.rollback()
        raise
    finally:
        _pg_release(conn)


def _pg_update_journal(uid: str, entry_id: str, changes: dict) -> dict | None:
    conn = _pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT payload FROM user_journal WHERE user_id=%s AND id=%s FOR UPDATE", (uid, entry_id))
            row = cur.fetchone()
            if row is None:
                conn.rollback()
                return None
            item = _journal_item(changes, _decode_journal_payload(row[0]))
            cur.execute(
                "UPDATE user_journal SET market=%s,payload=%s::jsonb WHERE user_id=%s AND id=%s",
                (item.get("market", "kr"), json.dumps(item, ensure_ascii=False), uid, entry_id),
            )
        conn.commit()
        return item
    except Exception:
        conn.rollback()
        raise
    finally:
        _pg_release(conn)


def _pg_delete_journal(uid: str, entry_id: str) -> bool:
    conn = _pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM user_journal WHERE user_id=%s AND id=%s", (uid, entry_id))
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        _pg_release(conn)

def _pg_holding_row(r) -> dict:
    return {
        "market": r[0], "symbol": r[1], "name": r[2],
        "quantity": str(r[3]), "avgPrice": str(r[4]),
        "stopPrice": str(r[5]) if r[5] is not None else "",
        "targetPrice": str(r[6]) if r[6] is not None else "",
        "broker": r[7] or "manual",
        "source": r[7] or "manual",
        "currentPrice": r[8],
        "evalAmount": r[9],
        "valuation": r[9],
        "profitLoss": r[10],
        "profitLossRate": r[11],
        "syncedAt": r[12],
    }

def _pg_watch_row(r) -> dict:
    return {"market": r[0], "symbol": r[1], "name": r[2], "memo": r[3] or "", "group": r[3] or ""}


# ══════════════════════════════════════════════════════════════════════
# SQLite 백엔드 (폴백 / 로컬)
# ══════════════════════════════════════════════════════════════════════

_sqlite_conn: sqlite3.Connection | None = None

def _sqlite_db_path() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "data").exists():
            return parent / "data" / "mone_users.db"
    return here.parent / "mone_users.db"

def _sqlite_get_conn() -> sqlite3.Connection:
    global _sqlite_conn
    if _sqlite_conn is None:
        path = _sqlite_db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _sqlite_conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        _sqlite_conn.row_factory = sqlite3.Row
        _sqlite_conn.execute("PRAGMA journal_mode=WAL")
        _sqlite_conn.executescript("""
        CREATE TABLE IF NOT EXISTS user_holdings (
            user_id TEXT NOT NULL, market TEXT NOT NULL, symbol TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '', quantity REAL NOT NULL DEFAULT 0,
            avg_price REAL NOT NULL DEFAULT 0, stop_price REAL, target_price REAL,
            broker TEXT DEFAULT 'manual', current_price REAL, eval_amount REAL,
            profit_loss REAL, profit_loss_rate REAL, synced_at INTEGER,
            updated_at INTEGER NOT NULL, PRIMARY KEY (user_id, market, symbol)
        );
        CREATE TABLE IF NOT EXISTS user_watchlist (
            user_id TEXT NOT NULL, market TEXT NOT NULL, symbol TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '', memo TEXT DEFAULT '', updated_at INTEGER NOT NULL,
            PRIMARY KEY (user_id, market, symbol)
        );
        CREATE TABLE IF NOT EXISTS user_journal (
            user_id TEXT NOT NULL, id TEXT NOT NULL, market TEXT NOT NULL,
            created_at TEXT NOT NULL, payload_json TEXT NOT NULL,
            PRIMARY KEY (user_id, id)
        );
        CREATE INDEX IF NOT EXISTS idx_user_journal_recent
            ON user_journal (user_id, created_at DESC);
        CREATE TABLE IF NOT EXISTS broker_connections (
            user_id TEXT NOT NULL, broker TEXT NOT NULL,
            connected INTEGER NOT NULL DEFAULT 1,
            connection_mode TEXT DEFAULT 'local_bridge',
            sync_status TEXT DEFAULT 'OK',
            last_sync REAL, connected_at REAL,
            account_no_hint TEXT DEFAULT '', item_count INTEGER DEFAULT 0,
            source TEXT DEFAULT 'local_bridge',
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (user_id, broker)
        );
        """)
        cols = {row["name"] for row in _sqlite_conn.execute("PRAGMA table_info(user_holdings)").fetchall()}
        migrations = {
            "broker": "ALTER TABLE user_holdings ADD COLUMN broker TEXT DEFAULT 'manual'",
            "current_price": "ALTER TABLE user_holdings ADD COLUMN current_price REAL",
            "eval_amount": "ALTER TABLE user_holdings ADD COLUMN eval_amount REAL",
            "profit_loss": "ALTER TABLE user_holdings ADD COLUMN profit_loss REAL",
            "profit_loss_rate": "ALTER TABLE user_holdings ADD COLUMN profit_loss_rate REAL",
            "synced_at": "ALTER TABLE user_holdings ADD COLUMN synced_at INTEGER",
        }
        for col, sql in migrations.items():
            if col not in cols:
                _sqlite_conn.execute(sql)
        _sqlite_conn.commit()
    return _sqlite_conn

def _sqlite_get_holdings(uid: str, market: str) -> list[dict]:
    conn = _sqlite_get_conn()
    if market == "all":
        rows = conn.execute(
            "SELECT * FROM user_holdings WHERE user_id=? ORDER BY market,symbol", (uid,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM user_holdings WHERE user_id=? AND market=? ORDER BY symbol", (uid, market)
        ).fetchall()
    return [{
        "market": r["market"], "symbol": r["symbol"], "name": r["name"],
        "quantity": str(r["quantity"]), "avgPrice": str(r["avg_price"]),
        "stopPrice": str(r["stop_price"]) if r["stop_price"] is not None else "",
        "targetPrice": str(r["target_price"]) if r["target_price"] is not None else "",
        "broker": r["broker"] or "manual",
        "source": r["broker"] or "manual",
        "currentPrice": r["current_price"],
        "evalAmount": r["eval_amount"],
        "valuation": r["eval_amount"],
        "profitLoss": r["profit_loss"],
        "profitLossRate": r["profit_loss_rate"],
        "syncedAt": r["synced_at"],
    } for r in rows]

def _sqlite_save_holdings(uid: str, items: list[dict]) -> int:
    conn = _sqlite_get_conn()
    now = int(time.time())
    markets: set[str] = {("us" if str(i.get("market","kr")).lower()=="us" else "kr") for i in items}
    for mk in markets:
        conn.execute("DELETE FROM user_holdings WHERE user_id=? AND market=?", (uid, mk))
    saved = 0
    for item in items:
        mk = "us" if str(item.get("market","kr")).lower()=="us" else "kr"
        sym = str(item.get("symbol","")).strip()
        if not sym:
            continue
        conn.execute("""
            INSERT OR REPLACE INTO user_holdings
            (user_id,market,symbol,name,quantity,avg_price,stop_price,target_price,broker,current_price,eval_amount,profit_loss,profit_loss_rate,synced_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (uid, mk, sym, str(item.get("name",sym)).strip(),
              _to_float(item.get("quantity",0)), _to_float(item.get("avgPrice",0)),
              _opt_float(item.get("stopPrice")), _opt_float(item.get("targetPrice")),
              str(item.get("broker") or item.get("source") or "manual").strip() or "manual",
              _to_float(item.get("currentPrice")),
              _to_float(item.get("evalAmount") or item.get("valuation")),
              _to_float(item.get("profitLoss")),
              _to_float(item.get("profitLossRate")),
              int(_to_float(item.get("syncedAt") or now) or now),
              now))
        saved += 1
    conn.commit()
    return saved

def _sqlite_get_watchlist(uid: str, market: str) -> list[dict]:
    conn = _sqlite_get_conn()
    if market == "all":
        rows = conn.execute(
            "SELECT * FROM user_watchlist WHERE user_id=? ORDER BY market,symbol", (uid,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM user_watchlist WHERE user_id=? AND market=? ORDER BY symbol", (uid, market)
        ).fetchall()
    return [{"market": r["market"], "symbol": r["symbol"], "name": r["name"],
             "memo": r["memo"] or "", "group": r["memo"] or ""} for r in rows]

def _sqlite_save_watchlist(uid: str, items: list[dict]) -> int:
    conn = _sqlite_get_conn()
    now = int(time.time())
    markets: set[str] = {("us" if str(i.get("market","kr")).lower()=="us" else "kr") for i in items}
    for mk in markets:
        conn.execute("DELETE FROM user_watchlist WHERE user_id=? AND market=?", (uid, mk))
    saved = 0
    for item in items:
        mk = "us" if str(item.get("market","kr")).lower()=="us" else "kr"
        sym = str(item.get("symbol","")).strip()
        if not sym:
            continue
        conn.execute("""
            INSERT OR REPLACE INTO user_watchlist (user_id,market,symbol,name,memo,updated_at)
            VALUES (?,?,?,?,?,?)
        """, (uid, mk, sym, str(item.get("name",sym)).strip(),
              str(item.get("memo", item.get("group",""))).strip(), now))
        saved += 1
    conn.commit()
    return saved


def _sqlite_get_journal(uid: str, market: str, limit: int) -> list[dict]:
    conn = _sqlite_get_conn()
    if market == "all":
        rows = conn.execute(
            "SELECT payload_json FROM user_journal WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
            (uid, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT payload_json FROM user_journal WHERE user_id=? AND market=? ORDER BY created_at DESC LIMIT ?",
            (uid, market, limit),
        ).fetchall()
    return [_decode_journal_payload(row["payload_json"]) for row in rows]


def _sqlite_add_journal(uid: str, item: dict) -> dict:
    conn = _sqlite_get_conn()
    conn.execute(
        "INSERT INTO user_journal (user_id,id,market,created_at,payload_json) VALUES (?,?,?,?,?)",
        (uid, item["id"], item["market"], item["createdAt"], json.dumps(item, ensure_ascii=False)),
    )
    conn.commit()
    return item


def _sqlite_update_journal(uid: str, entry_id: str, changes: dict) -> dict | None:
    conn = _sqlite_get_conn()
    row = conn.execute(
        "SELECT payload_json FROM user_journal WHERE user_id=? AND id=?", (uid, entry_id)
    ).fetchone()
    if row is None:
        return None
    item = _journal_item(changes, _decode_journal_payload(row["payload_json"]))
    conn.execute(
        "UPDATE user_journal SET market=?,payload_json=? WHERE user_id=? AND id=?",
        (item.get("market", "kr"), json.dumps(item, ensure_ascii=False), uid, entry_id),
    )
    conn.commit()
    return item


def _sqlite_delete_journal(uid: str, entry_id: str) -> bool:
    conn = _sqlite_get_conn()
    cur = conn.execute("DELETE FROM user_journal WHERE user_id=? AND id=?", (uid, entry_id))
    conn.commit()
    return cur.rowcount > 0


# ══════════════════════════════════════════════════════════════════════
# 공개 API (main.py에서 사용)
# ══════════════════════════════════════════════════════════════════════

def _decode_journal_payload(raw: Any) -> dict:
    if isinstance(raw, dict):
        return dict(raw)
    try:
        value = json.loads(str(raw or "{}"))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _journal_item(payload: dict, existing: dict | None = None) -> dict:
    base = dict(existing or {})
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    market = "us" if str(payload.get("market", base.get("market", "kr"))).lower() == "us" else "kr"
    tags = payload.get("tags", base.get("tags", []))
    if isinstance(tags, str):
        try:
            parsed_tags = json.loads(tags)
            tags = parsed_tags if isinstance(parsed_tags, list) else []
        except Exception:
            tags = []
    if not isinstance(tags, list):
        tags = []
    item = {
        "id": str(base.get("id") or uuid.uuid4().hex[:16]),
        "date": str(payload.get("date", base.get("date") or now[:10])).strip()[:10],
        "market": market,
        "symbol": str(payload.get("symbol", base.get("symbol", ""))).strip()[:32],
        "name": str(payload.get("name", base.get("name", ""))).strip()[:120],
        "action": str(payload.get("action", base.get("action", "NOTE"))).strip().upper()[:16],
        "price": _journal_number(payload.get("price", base.get("price", 0))),
        "qty": _journal_number(payload.get("qty", base.get("qty", 0))),
        "memo": str(payload.get("memo", base.get("memo", ""))).strip()[:2000],
        "review": str(payload.get("review", base.get("review", ""))).strip()[:4000],
        "result": str(payload.get("result", base.get("result", "PENDING"))).strip().upper()[:32],
        "returnPct": _journal_number(payload.get("returnPct", base.get("returnPct", 0))),
        "tags": tags[:20],
        "createdAt": str(base.get("createdAt") or now),
    }
    return item


def _journal_number(value: Any) -> float:
    number = _to_float(value)
    return number if math.isfinite(number) else 0.0

def sanitize_uid(raw: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_\-]", "", str(raw or ""))[:64]

def get_holdings(user_id: str, market: str = "all") -> list[dict]:
    uid = sanitize_uid(user_id)
    if not uid:
        return []
    try:
        if _use_postgres():
            return _pg_get_holdings(uid, market)
        return _sqlite_get_holdings(uid, market)
    except Exception as e:
        print(f"[db] get_holdings error: {e}")
        return []

def save_holdings(user_id: str, items: list[dict]) -> int:
    uid = sanitize_uid(user_id)
    if not uid:
        return 0
    try:
        if _use_postgres():
            return _pg_save_holdings(uid, items)
        return _sqlite_save_holdings(uid, items)
    except Exception as e:
        print(f"[db] save_holdings error: {e}")
        return 0

def get_watchlist(user_id: str, market: str = "all") -> list[dict]:
    uid = sanitize_uid(user_id)
    if not uid:
        return []
    try:
        if _use_postgres():
            return _pg_get_watchlist(uid, market)
        return _sqlite_get_watchlist(uid, market)
    except Exception as e:
        print(f"[db] get_watchlist error: {e}")
        return []

def save_watchlist(user_id: str, items: list[dict]) -> int:
    uid = sanitize_uid(user_id)
    if not uid:
        return 0
    try:
        if _use_postgres():
            return _pg_save_watchlist(uid, items)
        return _sqlite_save_watchlist(uid, items)
    except Exception as e:
        print(f"[db] save_watchlist error: {e}")
        return 0


def get_journal(user_id: str, market: str = "all", limit: int = 200) -> list[dict]:
    uid = sanitize_uid(user_id)
    if not uid:
        return []
    normalized_market = str(market or "all").lower()
    if normalized_market not in {"kr", "us", "all"}:
        normalized_market = "all"
    bounded_limit = max(1, min(int(limit or 200), 1000))
    if _use_postgres():
        return _pg_get_journal(uid, normalized_market, bounded_limit)
    with _SQLITE_JOURNAL_LOCK:
        return _sqlite_get_journal(uid, normalized_market, bounded_limit)


def add_journal(user_id: str, payload: dict) -> dict:
    uid = sanitize_uid(user_id)
    if not uid:
        raise ValueError("authenticated user id is required")
    item = _journal_item(payload)
    with journal_lock(uid):
        if _use_postgres():
            return _pg_add_journal(uid, item)
        with _SQLITE_JOURNAL_LOCK:
            return _sqlite_add_journal(uid, item)


def update_journal(user_id: str, entry_id: str, payload: dict) -> dict | None:
    uid = sanitize_uid(user_id)
    entry_id = str(entry_id or "").strip()
    if not uid or not entry_id:
        return None
    allowed = {key: payload[key] for key in ("memo", "review", "result", "returnPct", "tags") if key in payload}
    with journal_lock(uid):
        if _use_postgres():
            return _pg_update_journal(uid, entry_id, allowed)
        with _SQLITE_JOURNAL_LOCK:
            return _sqlite_update_journal(uid, entry_id, allowed)


def delete_journal(user_id: str, entry_id: str) -> bool:
    uid = sanitize_uid(user_id)
    entry_id = str(entry_id or "").strip()
    if not uid or not entry_id:
        return False
    with journal_lock(uid):
        if _use_postgres():
            return _pg_delete_journal(uid, entry_id)
        with _SQLITE_JOURNAL_LOCK:
            return _sqlite_delete_journal(uid, entry_id)

def migrate_user_data(from_user_id: str, to_user_id: str) -> dict:
    """익명 브라우저 ID로 저장된 보유/관심종목을 로그인 후 실제 사용자 ID로 이전한다.

    로그인 시 프론트의 userId가 익명 UUID → OAuth ID로 바뀌면서, 로그인 전에
    저장한 보유종목이 새 ID로는 조회되지 않아 사라지는 문제를 해결한다.
    대상(to) 계정에 이미 데이터가 있으면 덮어쓰지 않는다(각 시장 단위로 판단).
    """
    src = sanitize_uid(from_user_id)
    dst = sanitize_uid(to_user_id)
    result = {"holdings": 0, "watchlist": 0, "from": src, "to": dst}
    if not src or not dst or src == dst:
        return result
    try:
        # 보유종목: 대상에 없는 시장만 이전 (기존 로그인 데이터 보호)
        with holdings_lock(dst):
            src_holdings = get_holdings(src, "all")
            if src_holdings:
                dst_markets = {str(h.get("market", "kr")).lower() for h in get_holdings(dst, "all")}
                movable = [h for h in src_holdings if str(h.get("market", "kr")).lower() not in dst_markets]
                if movable:
                    # save_holdings는 시장 전체를 교체하므로, 대상의 기존 항목과 합쳐 저장
                    merged = get_holdings(dst, "all") + movable
                    result["holdings"] = save_holdings(dst, merged)
        # 관심종목: 대상에 없는 시장만 이전
        src_watch = get_watchlist(src, "all")
        if src_watch:
            dst_watch_markets = {str(w.get("market", "kr")).lower() for w in get_watchlist(dst, "all")}
            movable_w = [w for w in src_watch if str(w.get("market", "kr")).lower() not in dst_watch_markets]
            if movable_w:
                merged_w = get_watchlist(dst, "all") + movable_w
                result["watchlist"] = save_watchlist(dst, merged_w)
    except Exception as e:
        print(f"[db] migrate_user_data error: {e}")
        result["error"] = str(e)[:120]
    return result

def save_broker_connection(user_id: str, broker: str, record: dict) -> None:
    uid = sanitize_uid(user_id)
    if not uid:
        return
    now = int(time.time())
    try:
        if _use_postgres():
            conn = _pg_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO broker_connections
                        (user_id,broker,connected,connection_mode,sync_status,last_sync,
                         connected_at,account_no_hint,item_count,source,updated_at)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (user_id,broker) DO UPDATE SET
                            connected=EXCLUDED.connected,
                            connection_mode=EXCLUDED.connection_mode,
                            sync_status=EXCLUDED.sync_status,
                            last_sync=EXCLUDED.last_sync,
                            connected_at=EXCLUDED.connected_at,
                            account_no_hint=EXCLUDED.account_no_hint,
                            item_count=EXCLUDED.item_count,
                            source=EXCLUDED.source,
                            updated_at=EXCLUDED.updated_at
                    """, (
                        uid, broker.lower().strip(),
                        1 if record.get("connected", True) else 0,
                        record.get("connection_mode", "local_bridge"),
                        record.get("sync_status", "OK"),
                        record.get("last_sync"), record.get("connected_at"),
                        record.get("account_no_hint", ""),
                        int(record.get("item_count", 0)),
                        record.get("source", "local_bridge"),
                        now,
                    ))
                conn.commit()
            finally:
                _pg_release(conn)
        else:
            conn = _sqlite_get_conn()
            conn.execute("""
                INSERT OR REPLACE INTO broker_connections
                (user_id,broker,connected,connection_mode,sync_status,last_sync,
                 connected_at,account_no_hint,item_count,source,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """, (
                uid, broker.lower().strip(),
                1 if record.get("connected", True) else 0,
                record.get("connection_mode", "local_bridge"),
                record.get("sync_status", "OK"),
                record.get("last_sync"), record.get("connected_at"),
                record.get("account_no_hint", ""),
                int(record.get("item_count", 0)),
                record.get("source", "local_bridge"),
                now,
            ))
            conn.commit()
    except Exception as e:
        print(f"[db] save_broker_connection error: {e}")


def get_broker_connection(user_id: str, broker: str) -> dict | None:
    uid = sanitize_uid(user_id)
    if not uid:
        return None
    bk = broker.lower().strip()
    try:
        if _use_postgres():
            conn = _pg_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT connected,connection_mode,sync_status,last_sync,connected_at,"
                        "account_no_hint,item_count,source FROM broker_connections "
                        "WHERE user_id=%s AND broker=%s", (uid, bk)
                    )
                    row = cur.fetchone()
            finally:
                _pg_release(conn)
        else:
            conn = _sqlite_get_conn()
            row = conn.execute(
                "SELECT connected,connection_mode,sync_status,last_sync,connected_at,"
                "account_no_hint,item_count,source FROM broker_connections "
                "WHERE user_id=? AND broker=?", (uid, bk)
            ).fetchone()
        if not row:
            return None
        return {
            "broker": bk,
            "connected": bool(row[0]),
            "connectionMode": row[1] or "local_bridge",
            "status": row[2] or "OK",
            "lastSync": row[3],
            "connectedAt": row[4],
            "accountNoHint": row[5] or "",
            "itemCount": row[6] or 0,
            "source": row[7] or "local_bridge",
        }
    except Exception as e:
        print(f"[db] get_broker_connection error: {e}")
        return None


def backend_info() -> dict:
    return {
        "backend": "postgresql" if _use_postgres() else "sqlite",
        "configured": _use_postgres(),
    }


# ── 유틸 ─────────────────────────────────────────────────────────────

def _to_float(value: Any) -> float:
    try:
        return float(str(value).replace(",", "") or 0)
    except Exception:
        return 0.0

def _opt_float(value: Any) -> float | None:
    if value is None or str(value).strip() in ("", "0", "0.0"):
        return None
    try:
        v = float(str(value).replace(",", ""))
        return v if v > 0 else None
    except Exception:
        return None
