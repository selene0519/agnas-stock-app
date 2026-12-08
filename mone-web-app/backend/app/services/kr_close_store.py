"""Private storage for daily KRX bars collected through KIS."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field, StringConstraints, model_validator

from app import db

router = APIRouter(prefix="/api/admin/kr-close-bars", include_in_schema=False)
Symbol = Annotated[str, StringConstraints(pattern=r"^[0-9]{6}$")]
Price = Annotated[int, Field(gt=0, le=10**12)]
Quantity = Annotated[int, Field(ge=0, le=10**18)]


class CloseBatch(BaseModel):
    session: date
    bars: dict[Symbol, tuple[Price, Price, Price, Price, Quantity, Quantity]] = Field(
        min_length=1, max_length=5000
    )

    @model_validator(mode="after")
    def validate_prices(self):
        if any(not low <= min(opening, close) <= max(opening, close) <= high
               for opening, high, low, close, _, _ in self.bars.values()):
            raise ValueError("Inconsistent OHLC")
        return self


def _connection():
    if not db._use_postgres():
        raise HTTPException(503, "Durable daily bar storage unavailable")
    return db._pg_conn()


@router.post("")
def save_close_batch(batch: CloseBatch, response: Response):
    from psycopg2.extras import Json

    response.headers["Cache-Control"] = "private, no-store"
    conn = _connection()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO mone_private.kr_close_bars AS stored (session, bars)
                VALUES (%s, %s)
                ON CONFLICT (session) DO UPDATE SET bars = stored.bars || EXCLUDED.bars
                """,
                (batch.session, Json(batch.bars)),
            )
    finally:
        db._pg_release(conn)
    return {"session": batch.session, "saved": len(batch.bars)}


@router.get("")
def get_close_batches(
    response: Response,
    before: date | None = None,
    limit: int = Query(default=10, ge=1, le=10),
):
    response.headers["Cache-Control"] = "private, no-store"
    conn = _connection()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT session, bars FROM mone_private.kr_close_bars
                WHERE session < %s ORDER BY session DESC LIMIT %s
                """,
                (before or date.max, limit),
            )
            batches = [{"session": session, "bars": bars} for session, bars in cur.fetchall()]
            cur.execute("SELECT min(session) FROM mone_private.kr_close_bars")
            first_session, = cur.fetchone()
    finally:
        db._pg_release(conn)
    return {"batches": batches, "firstSession": first_session}
