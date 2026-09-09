"""테스트 공통 fixture.

진에어 실응답이 아직 하나도 없다. 그래서 여기 있는 테스트는 **파싱 결과를
지어내지 않는다** — 스키마 제약, 어댑터 계약, 러너 배선만 본다. 응답 본문을
읽어야 하는 테스트(parse의 실제 동작, OK 경로 수집)는 실응답을 캡처한 뒤에
쓴다.
"""

from __future__ import annotations

import pytest

from ftd import db
from ftd.adapter import RawCapture

#: FK를 채우기 위해 등록하는 코드. 공항 마스터는 원래 항공사 응답으로 채운다.
TEST_IATA = ["ICN", "PUS", "CJU", "KIX", "NRT", "FUK", "CTS", "OKA"]


@pytest.fixture
def conn(tmp_path):
    """임시 DB. data/ 아래 실제 수집 데이터는 건드리지 않는다."""
    c = db.connect(tmp_path / "t.db")
    db.upsert_airports(c, [{"iata": code} for code in TEST_IATA])
    yield c
    c.close()


def bodyless_capture(origin="ICN", destination="KIX", error="Timeout") -> RawCapture:
    """응답을 못 받은 capture. 본문을 지어내지 않고 FK만 채울 때 쓴다."""
    return RawCapture(
        carrier="LJ", endpoint="fare_calendar", captured_at="2026-09-09T00:00:00Z",
        request_url="https://example.invalid/fare", req_origin=origin,
        req_destination=destination, req_trip_type="OW", req_pos="KOR",
        req_currency="KRW", req_date_from="2026-10-01", req_date_to="2026-11-30",
        parser_version="v0", transport_error=error,
    )


@pytest.fixture
def capture_id(conn):
    return db.insert_raw_capture(conn, "run-test", bodyless_capture())
