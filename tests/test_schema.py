"""스키마 불변식 테스트.

가격 값은 사용자가 실제 조회에서 확인한 실측치다(지어낸 항공편이 아니다).
    KIX->ICN / RT  / KOR = 111,900
    KIX->ICN / OW  / JPN = 149,200
    달력 표시 78,000  vs  실제 조회 76,500
"""

from __future__ import annotations

import gzip
import os
import sqlite3
from dataclasses import replace

import pytest

from ftd import db
from ftd.adapter import PriceObs
from tests.conftest import bodyless_capture


def _obs(**over) -> PriceObs:
    base = dict(carrier="LJ", origin="KIX", destination="ICN",
                travel_date="2026-10-01", trip_type="OW", point_of_sale="KOR",
                currency="KRW", price_kind="calendar", amount=100000)
    base.update(over)
    return PriceObs(**base)


# --- 자연키 -----------------------------------------------------------------


def test_natural_key_has_all_eight_axes():
    assert PriceObs.NATURAL_KEY == (
        "carrier", "origin", "destination", "travel_date",
        "trip_type", "point_of_sale", "currency", "price_kind",
    )


def test_natural_key_columns_declared_not_null(conn):
    info = {r["name"]: r for r in conn.execute("PRAGMA table_info(price_obs)")}
    for col in PriceObs.NATURAL_KEY:
        assert info[col]["notnull"] == 1, f"{col}이 NULL 허용이다"


def test_trip_type_and_pos_separate_real_measurements(conn, capture_id):
    """실측: 같은 KIX->ICN인데 RT/KOR과 OW/JPN의 가격이 다르다."""
    rt = _obs(trip_type="RT_OUT", point_of_sale="KOR", amount=111900,
              pair_date="2026-10-08", itinerary_key="set-1")
    ow = _obs(trip_type="OW", point_of_sale="JPN", amount=149200)
    db.insert_price_obs(conn, capture_id, "2026-09-09T00:00:00Z", "v1", [rt, ow])

    assert rt.key() != ow.key()
    rows = conn.execute(
        "SELECT trip_type, point_of_sale, amount FROM price_obs ORDER BY amount"
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("RT_OUT", "KOR", 111900),
        ("OW", "JPN", 149200),
    ]


def test_round_trip_calendar_component_can_be_stored_without_pair_date(conn, capture_id):
    row = _obs(trip_type="RT_IN", amount=111900)
    db.insert_price_obs(conn, capture_id, "2026-09-09T00:00:00Z", "v1", [row])
    stored = conn.execute("SELECT pair_date, itinerary_key FROM price_obs").fetchone()
    assert tuple(stored) == (None, None)


def test_price_kind_separates_calendar_and_availability(conn, capture_id):
    """실측: 달력 표시 78,000원, 실제 조회 76,500원. 뭉개지면 안 된다."""
    cal = _obs(price_kind="calendar", amount=78000)
    avail = _obs(price_kind="availability", amount=76500)
    assert cal.key() != avail.key()
    db.insert_price_obs(conn, capture_id, "2026-09-09T00:00:00Z", "v1", [cal, avail])
    assert conn.execute("SELECT count(*) FROM price_obs").fetchone()[0] == 2


# --- amount는 정수 ----------------------------------------------------------


def test_amount_column_is_integer(conn):
    """KRW/JPY는 소수점이 없다. 부동소수점이면 경로 합산에서 어긋난다."""
    info = {r["name"]: r["type"] for r in conn.execute("PRAGMA table_info(price_obs)")}
    assert info["amount"] == "INTEGER"
    info = {r["name"]: r["type"] for r in conn.execute("PRAGMA table_info(fare_override)")}
    assert info["amount"] == "INTEGER"


def test_amount_stays_integer_through_db(conn, capture_id):
    db.insert_price_obs(conn, capture_id, "2026-09-09T00:00:00Z", "v1", [_obs(amount=76500)])
    stored = conn.execute("SELECT amount FROM price_obs").fetchone()[0]
    assert stored == 76500
    assert isinstance(stored, int)


def test_zero_amount_is_rejected_by_db(conn, capture_id):
    """어댑터를 우회해 직접 넣어도 DB가 막는다."""
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO price_obs (capture_id, observed_at, parsed_at, parser_version,"
            " carrier, origin, destination, travel_date, trip_type, point_of_sale,"
            " currency, price_kind, amount) "
            "VALUES (?,?,?,?,'LJ','KIX','ICN','2026-10-01','OW','KOR','KRW','calendar',0)",
            (capture_id, "2026-09-09T00:00:00Z", "2026-09-09T00:00:00Z", "v1"),
        )


def test_null_amount_is_allowed(conn, capture_id):
    """미판매/매진은 NULL. 행 자체는 남는다."""
    db.insert_price_obs(conn, capture_id, "2026-09-09T00:00:00Z", "v1", [_obs(amount=None)])
    assert conn.execute("SELECT amount FROM price_obs").fetchone()[0] is None


# --- append-only / 불변 -----------------------------------------------------


def test_price_obs_rejects_update_and_delete(conn, capture_id):
    db.insert_price_obs(conn, capture_id, "2026-09-09T00:00:00Z", "v1", [_obs()])
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE price_obs SET amount = 1")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM price_obs")
    assert conn.execute("SELECT count(*) FROM price_obs").fetchone()[0] == 1


def test_raw_capture_rejects_update_and_delete(conn, capture_id):
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        conn.execute("UPDATE raw_capture SET http_status = 500")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        conn.execute("DELETE FROM raw_capture")


# --- 공항 마스터 -------------------------------------------------------------


def test_airport_master_is_filled_by_upsert_only(conn):
    """새 DB의 공항 마스터는 비어 있다. 하드코딩된 목록이 없다."""
    fresh = db.connect(":memory:")
    assert fresh.execute("SELECT count(*) FROM airport").fetchone()[0] == 0


def test_upsert_airports_accepts_code_only_and_fills_in_later(conn, capture_id):
    """응답에 없는 필드를 지어내지 않는다. 나중에 온 값으로 채운다."""
    db.upsert_airports(conn, [{"iata": "MYJ"}])
    row = conn.execute("SELECT * FROM airport WHERE iata='MYJ'").fetchone()
    assert row["name"] is None and row["tz"] is None

    db.upsert_airports(conn, [{"iata": "MYJ", "name": "Matsuyama", "country": "JP"}],
                       source_capture_id=capture_id)
    row = conn.execute("SELECT * FROM airport WHERE iata='MYJ'").fetchone()
    assert (row["name"], row["country"]) == ("Matsuyama", "JP")
    assert row["source_capture_id"] == capture_id


def test_upsert_does_not_erase_known_fields_with_null(conn):
    db.upsert_airports(conn, [{"iata": "MYJ", "name": "Matsuyama"}])
    db.upsert_airports(conn, [{"iata": "MYJ"}])
    assert conn.execute("SELECT name FROM airport WHERE iata='MYJ'").fetchone()[0] == "Matsuyama"


def test_unknown_airport_is_rejected(conn, capture_id):
    """마스터에 없는 공항은 조용히 드롭되지 않고 INSERT가 실패한다."""
    with pytest.raises(sqlite3.IntegrityError):
        db.insert_price_obs(conn, capture_id, "2026-09-09T00:00:00Z", "v1",
                            [_obs(destination="ZZZ")])


# --- raw_capture 원본 보존 ---------------------------------------------------


def test_raw_body_roundtrips_byte_for_byte(conn):
    """BLOB 저장 계층 테스트. 응답을 흉내 내지 않으려고 난수 바이트를 쓴다."""
    blob = os.urandom(4096)
    cap = replace(bodyless_capture(), transport_error=None, http_status=200, body=blob)
    cid = db.insert_raw_capture(conn, "run-test", cap)
    row = conn.execute("SELECT * FROM raw_capture WHERE capture_id=?", (cid,)).fetchone()
    assert gzip.decompress(row["body_gzip"]) == blob
    assert row["body_bytes"] == len(blob)
    assert db.load_capture(conn, cid).body == blob


def test_capture_without_response_is_still_recorded(conn, capture_id):
    row = conn.execute("SELECT * FROM raw_capture WHERE capture_id=?", (capture_id,)).fetchone()
    assert row["http_status"] is None and row["transport_error"] == "Timeout"
    assert row["body_gzip"] is None


# --- fare_override ----------------------------------------------------------


def test_fare_override_soft_delete(conn):
    oid = db.add_fare_override(conn, source="newsletter", carrier="LJ", origin="ICN",
                               destination="KIX", travel_date="2026-10-01",
                               trip_type="OW", point_of_sale="KOR", currency="KRW",
                               amount=59000, note="특가")
    assert conn.execute("SELECT count(*) FROM fare_override_live").fetchone()[0] == 1

    db.soft_delete_fare_override(conn, oid, reason="판매 종료")
    assert conn.execute("SELECT count(*) FROM fare_override_live").fetchone()[0] == 0
    row = conn.execute("SELECT * FROM fare_override WHERE override_id=?", (oid,)).fetchone()
    assert row["deleted_reason"] == "판매 종료" and row["price_kind"] == "manual"
