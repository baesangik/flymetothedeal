"""SQLite 접근. 스키마 적용, 단일 writer(flock), 3층 테이블 읽고 쓰기.

하드 룰
    * ``raw_capture``, ``price_obs``에 UPDATE/DELETE를 하지 않는다.
      실수해도 스키마의 트리거가 막는다.
    * ``amount = 0``은 저장되지 않는다(CHECK). 미판매는 NULL.
    * ``fare_override``만 사람이 고칠 수 있고, 무를 때는 soft delete를 쓴다.

DB 파일은 ``data/ftd.db``다. 구 수집기가 쓰던 ``data/prices.db``와는 스키마가
달라 같은 파일에 섞지 않는다(구 파일은 그대로 둔다).
"""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

from ftd.adapter import PriceObs, RawCapture

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "ftd.db"
DEFAULT_LOCK = ROOT / "data" / "collect.lock"
SCHEMA = ROOT / "schema.sql"


def utc_now() -> str:
    """UTC ISO8601. 모든 시각 컬럼은 이 형식만 쓴다."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id() -> str:
    return str(uuid.uuid4())


class AlreadyRunning(RuntimeError):
    """다른 수집 프로세스가 이미 돌고 있다."""


class SingleWriterLock:
    """flock 기반 단일 writer 보장. 비블로킹 — 겹치면 즉시 죽는다."""

    def __init__(self, path: Path = DEFAULT_LOCK):
        self.path = Path(path)
        self._fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "w")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            self._fh.close()
            self._fh = None
            raise AlreadyRunning(f"다른 프로세스가 {self.path}를 잡고 있다") from e
        self._fh.write(utc_now())
        self._fh.flush()
        return self

    def __exit__(self, *exc):
        if self._fh is not None:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None
        return False


def connect(db_path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    """스키마를 적용하고 연결을 돌려준다. 공항 마스터도 채운다."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA.read_text())
    conn.execute("PRAGMA foreign_keys = ON")  # executescript가 트랜잭션을 열면서 꺼질 수 있다
    return conn


def upsert_airports(conn: sqlite3.Connection, rows: list[dict],
                    source_capture_id: str | None = None) -> int:
    """항공사 공항 목록 응답에서 나온 공항을 마스터에 반영한다.

    ``airport``를 채우는 유일한 경로다. 공항 목록을 코드에 손으로 적지 않는다 —
    일본만 공항이 97개고, 우리가 아는 만큼만 적으면 나머지가 FK로 터진다.

    각 행은 ``iata``가 필수이고 ``name``/``country``/``region``/``tz``는 응답에
    있으면 채운다. 없는 필드를 지어내지 않는다(NULL로 둔다).

    마스터라서 갱신을 허용한다. 다만 이미 값이 있는 필드를 NULL로 덮지는 않는다.
    """
    now = utc_now()
    n = 0
    for r in rows:
        conn.execute(
            """
            INSERT INTO airport (iata, name, country, region, tz,
                                 source_capture_id, added_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(iata) DO UPDATE SET
                name       = COALESCE(excluded.name, airport.name),
                country    = COALESCE(excluded.country, airport.country),
                region     = COALESCE(excluded.region, airport.region),
                tz         = COALESCE(excluded.tz, airport.tz),
                source_capture_id = COALESCE(excluded.source_capture_id,
                                             airport.source_capture_id),
                updated_at = excluded.updated_at
            """,
            (r["iata"], r.get("name"), r.get("country"), r.get("region"), r.get("tz"),
             source_capture_id, now, now),
        )
        n += 1
    return n


def known_airports(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT iata FROM airport")}


# ---------------------------------------------------------------------------
# 1층: raw_capture
# ---------------------------------------------------------------------------

_CAPTURE_COLS = (
    "capture_id", "run_id", "carrier", "endpoint", "captured_at",
    "request_url", "request_method", "request_body",
    "req_origin", "req_destination", "req_trip_type", "req_pos",
    "req_currency", "req_date_from", "req_date_to",
    "http_status", "transport_error", "content_type",
    "body_gzip", "body_bytes", "body_sha256", "parser_version",
)


def insert_raw_capture(conn: sqlite3.Connection, run_id: str, cap: RawCapture) -> str:
    """응답 원본을 gzip으로 눌러 저장한다. 커밋 순서상 항상 파싱보다 먼저다."""
    capture_id = cap.capture_id or new_id()
    body = cap.body
    values = {
        "capture_id": capture_id,
        "run_id": run_id,
        "carrier": cap.carrier,
        "endpoint": cap.endpoint,
        "captured_at": cap.captured_at,
        "request_url": cap.request_url,
        "request_method": cap.request_method,
        "request_body": cap.request_body,
        "req_origin": cap.req_origin,
        "req_destination": cap.req_destination,
        "req_trip_type": cap.req_trip_type,
        "req_pos": cap.req_pos,
        "req_currency": cap.req_currency,
        "req_date_from": cap.req_date_from,
        "req_date_to": cap.req_date_to,
        "http_status": cap.http_status,
        "transport_error": cap.transport_error,
        "content_type": cap.content_type,
        "body_gzip": None if body is None else gzip.compress(body, mtime=0),
        "body_bytes": None if body is None else len(body),
        "body_sha256": None if body is None else hashlib.sha256(body).hexdigest(),
        "parser_version": cap.parser_version,
    }
    conn.execute(
        f"INSERT INTO raw_capture ({', '.join(_CAPTURE_COLS)}) "
        f"VALUES ({', '.join('?' for _ in _CAPTURE_COLS)})",
        tuple(values[c] for c in _CAPTURE_COLS),
    )
    return capture_id


def load_capture(conn: sqlite3.Connection, capture_id: str) -> RawCapture:
    """저장된 원본을 다시 :class:`RawCapture`로 되돌린다. 재파싱의 입력이다."""
    row = conn.execute(
        "SELECT * FROM raw_capture WHERE capture_id = ?", (capture_id,)
    ).fetchone()
    if row is None:
        raise KeyError(f"capture_id={capture_id} 없음")
    return _row_to_capture(row)


def _row_to_capture(row: sqlite3.Row) -> RawCapture:
    body = None if row["body_gzip"] is None else gzip.decompress(row["body_gzip"])
    return RawCapture(
        carrier=row["carrier"],
        endpoint=row["endpoint"],
        captured_at=row["captured_at"],
        request_url=row["request_url"],
        req_origin=row["req_origin"],
        req_destination=row["req_destination"],
        req_trip_type=row["req_trip_type"],
        req_pos=row["req_pos"],
        req_currency=row["req_currency"],
        req_date_from=row["req_date_from"],
        req_date_to=row["req_date_to"],
        parser_version=row["parser_version"],
        request_method=row["request_method"],
        request_body=row["request_body"],
        http_status=row["http_status"],
        transport_error=row["transport_error"],
        content_type=row["content_type"],
        body=body,
        capture_id=row["capture_id"],
    )


def captures_since(conn: sqlite3.Connection, carrier: str, since: str):
    """``since`` 이후 본문을 받은 원본의 요청 축과 가격 행 유무. 본문은 읽지 않는다."""
    rows = conn.execute(
        "SELECT capture_id, req_origin, req_destination, req_date_from, captured_at, "
        "request_url, capture_id IN (SELECT capture_id FROM price_obs "
        "WHERE carrier = ? AND observed_at >= ?) AS has_rows "
        "FROM raw_capture WHERE carrier = ? AND captured_at >= ? AND body_gzip IS NOT NULL "
        "ORDER BY captured_at", (carrier, since, carrier, since))
    return [(row, bool(row["has_rows"])) for row in rows]


def iter_captures(conn: sqlite3.Connection, carrier: str | None = None,
                  run_id: str | None = None, endpoint: str | None = None):
    """저장된 원본을 순회한다. 파서를 고친 뒤 전체 재파싱할 때 쓴다."""
    where, params = ["body_gzip IS NOT NULL"], []
    for col, val in (("carrier", carrier), ("run_id", run_id), ("endpoint", endpoint)):
        if val is not None:
            where.append(f"{col} = ?")
            params.append(val)
    sql = f"SELECT * FROM raw_capture WHERE {' AND '.join(where)} ORDER BY captured_at, capture_id"
    for row in conn.execute(sql, params):
        yield _row_to_capture(row)


# ---------------------------------------------------------------------------
# 2층: price_obs (append-only)
# ---------------------------------------------------------------------------

_OBS_COLS = (
    "capture_id", "observed_at", "parsed_at", "parser_version",
    "carrier", "origin", "destination", "travel_date",
    "trip_type", "point_of_sale", "currency", "price_kind",
    "amount", "pair_date", "itinerary_key", "extras",
)


def insert_price_obs(conn: sqlite3.Connection, capture_id: str, observed_at: str,
                     parser_version: str, rows: list[PriceObs],
                     parsed_at: str | None = None) -> int:
    """price_obs에 append 한다. UPDATE/DELETE는 하지 않는다.

    ``observed_at``은 관측(=capture) 시각, ``parsed_at``은 이 행을 만든 시각이다.
    재파싱하면 observed_at은 그대로고 parsed_at/parser_version만 새로 찍힌다.
    """
    if not rows:
        return 0
    parsed_at = parsed_at or utc_now()
    conn.executemany(
        f"INSERT INTO price_obs ({', '.join(_OBS_COLS)}) "
        f"VALUES ({', '.join('?' for _ in _OBS_COLS)})",
        [
            (capture_id, observed_at, parsed_at, parser_version,
             r.carrier, r.origin, r.destination, r.travel_date,
             r.trip_type, r.point_of_sale, r.currency, r.price_kind,
             r.amount, r.pair_date, r.itinerary_key, r.extras_json())
            for r in rows
        ],
    )
    return len(rows)


def vanished_fares(conn: sqlite3.Connection, cap: RawCapture,
                   directions: list[tuple[str, str]],
                   rows: list[PriceObs]) -> list[PriceObs]:
    """``cap``이 물은 날 중 전에는 가격이 있었는데 이번 결과(``rows``)에 없는 것.

    그대로 두면 지금 살 수 없는 옛 가격이 최신값으로 남으므로 ``amount=None`` 행으로
    만들어 돌려준다. ``cap``보다 나중에 관측한 가격은 건드리지 않는다(재파싱).
    """
    seen = {(r.origin, r.destination, r.travel_date, r.trip_type) for r in rows}
    trip_types = ("OW", "OW") if cap.req_trip_type == "OW" else ("RT_OUT", "RT_IN")
    gone = []
    for origin, destination in directions:
        for row in conn.execute(
            """
            SELECT travel_date, trip_type, amount, observed_at, max(obs_id) FROM price_obs
            WHERE carrier = ? AND origin = ? AND destination = ?
              AND travel_date BETWEEN ? AND ? AND trip_type IN (?, ?)
              AND point_of_sale = ? AND currency = ? AND price_kind = 'calendar'
            GROUP BY travel_date, trip_type
            """,
            (cap.carrier, origin, destination, cap.req_date_from, cap.req_date_to,
             *trip_types, cap.req_pos, cap.req_currency),
        ):
            if (row["amount"] is None or row["observed_at"] > cap.captured_at
                    or (origin, destination, row["travel_date"], row["trip_type"]) in seen):
                continue
            gone.append(PriceObs(
                carrier=cap.carrier, origin=origin, destination=destination,
                travel_date=row["travel_date"], trip_type=row["trip_type"],
                point_of_sale=cap.req_pos, currency=cap.req_currency,
                price_kind="calendar", amount=None, extras={"absent_from_response": True},
            ))
    return gone


# ---------------------------------------------------------------------------
# 3층 마스터
# ---------------------------------------------------------------------------


def insert_route_offer(conn: sqlite3.Connection, run_id: str, observed_at: str,
                       carrier: str, offered: list, excluded: set) -> None:
    """한 실행에서 조사한 항공사 노선표를 남긴다(``excluded``는 (o, d) 집합)."""
    conn.execute("BEGIN")
    try:
        conn.executemany(
            """
            INSERT INTO route_offer (run_id, observed_at, carrier, origin, destination, excluded)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (run_id, observed_at, carrier, r.origin, r.destination,
                 int((r.origin, r.destination) in excluded))
                for r in offered
            ],
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def last_route_offer(conn: sqlite3.Connection, carrier: str) -> set[tuple[str, str]] | None:
    """직전 조사의 노선 집합. 조사 이력이 없으면 None."""
    row = conn.execute(
        "SELECT run_id FROM route_offer WHERE carrier = ? ORDER BY offer_id DESC LIMIT 1",
        (carrier,),
    ).fetchone()
    if row is None:
        return None
    return {
        (r[0], r[1]) for r in conn.execute(
            "SELECT origin, destination FROM route_offer WHERE carrier = ? AND run_id = ?",
            (carrier, row[0]),
        )
    }


def routes_observed_since(conn: sqlite3.Connection, carrier: str,
                          since: str) -> set[tuple[str, str]]:
    """``since``(UTC ISO8601) 이후 ``route_snapshot``이 하나라도 있는 방향들.

    가격이든 명시적 미운항이든 그 노선을 실제로 관측했다는 뜻이다.
    """
    return {
        (r[0], r[1]) for r in conn.execute(
            "SELECT DISTINCT origin, destination FROM route_snapshot "
            "WHERE carrier = ? AND observed_at >= ?",
            (carrier, since),
        )
    }


def insert_route_snapshot(conn: sqlite3.Connection, capture_id: str, observed_at: str,
                          carrier: str, origin: str, destination: str,
                          rows: list[PriceObs], extras: str | None = None) -> int:
    """capture 1건에서 관측된 운항 사실을 남긴다.

    ``is_operating``은 "가격이 하나라도 붙은 여행일이 있었는가"다. 추측이 아니라
    이 capture에서 실제로 본 것만 적는다.
    """
    priced = [r.travel_date for r in rows if r.amount is not None]
    cur = conn.execute(
        """
        INSERT INTO route_snapshot (
            observed_at, capture_id, carrier, origin, destination,
            is_operating, first_travel_date, last_travel_date, n_dates, n_priced, extras
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """,
        (observed_at, capture_id, carrier, origin, destination,
         1 if priced else 0,
         min(priced) if priced else None,
         max(priced) if priced else None,
         len(rows), len(priced), extras),
    )
    return cur.lastrowid


def add_fare_override(conn: sqlite3.Connection, source: str, carrier: str, origin: str,
                      destination: str, travel_date: str, trip_type: str,
                      point_of_sale: str, currency: str, amount: float | None,
                      pair_date: str | None = None, note: str | None = None,
                      valid_from: str | None = None, valid_to: str | None = None) -> int:
    """뉴스레터 특가를 수동으로 넣는다. price_kind는 항상 'manual'."""
    cur = conn.execute(
        """
        INSERT INTO fare_override (
            created_at, source, note, carrier, origin, destination, travel_date,
            trip_type, point_of_sale, currency, price_kind, amount,
            pair_date, valid_from, valid_to
        ) VALUES (?,?,?,?,?,?,?,?,?,?,'manual',?,?,?,?)
        """,
        (utc_now(), source, note, carrier, origin, destination, travel_date,
         trip_type, point_of_sale, currency, amount, pair_date, valid_from, valid_to),
    )
    return cur.lastrowid


def soft_delete_fare_override(conn: sqlite3.Connection, override_id: int, reason: str) -> None:
    """수동 입력을 무른다. 행을 지우지 않고 deleted_at을 찍는다."""
    conn.execute(
        "UPDATE fare_override SET deleted_at = ?, deleted_reason = ? "
        "WHERE override_id = ? AND deleted_at IS NULL",
        (utc_now(), reason, override_id),
    )
