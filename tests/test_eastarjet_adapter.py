"""이스타항공 예약 API에서 직접 저장한 왕복 달력 응답으로 검증한다."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from ftd import runner
from ftd.adapter import (
    CarrierAdapter,
    NoFareError,
    NonIntegerAmountError,
    ParseError,
    RawCapture,
    Route,
)
from ftd.eastarjet_adapter import (
    FARE_URL,
    EastarJetAdapter,
    UnsupportedRequest,
    _calendar_windows,
)

RAW = Path(__file__).parent / "fixtures" / "raw"
CALENDAR = RAW / "eastarjet_icnkix_rt_20260911.json"
CALENDAR_TAIL = RAW / "eastarjet_icnkix_rt_tail_20260911.json"


def _capture(*, tail: bool = False) -> RawCapture:
    date_from = "2027-03-01" if tail else "2026-09-11"
    date_to = "2027-03-09" if tail else "2026-11-30"
    request = {
        "arrvStationCode": "KIX",
        "deptStationCode": "ICN",
        "currency": "KRW",
        "startDate": date_from,
        "endDate": date_to,
    }
    return RawCapture(
        carrier="ZE",
        endpoint="calendar_rt",
        captured_at="2026-09-11T05:42:44Z",
        request_url=FARE_URL,
        request_method="POST",
        request_body=json.dumps(request, separators=(",", ":")),
        req_origin="ICN",
        req_destination="KIX",
        req_trip_type="RT",
        req_pos="KOR",
        req_currency="KRW",
        req_date_from=date_from,
        req_date_to=date_to,
        parser_version=EastarJetAdapter.parser_version,
        http_status=200,
        content_type="application/json",
        body=(CALENDAR_TAIL if tail else CALENDAR).read_bytes(),
    )


def test_satisfies_carrier_adapter_protocol_without_starting_browser(tmp_path):
    adapter = EastarJetAdapter(profile_dir=tmp_path / "profile")
    assert isinstance(adapter, CarrierAdapter)


def test_180_days_are_requested_in_frontend_sized_windows():
    assert _calendar_windows(date(2026, 9, 11), 180) == [
        (date(2026, 9, 11), date(2026, 11, 30)),
        (date(2026, 12, 1), date(2027, 2, 28)),
        (date(2027, 3, 1), date(2027, 3, 9)),
    ]


def test_parse_real_response_splits_directions_and_preserves_fare_categories():
    rows = EastarJetAdapter(profile_dir=None).parse(_capture())

    assert len(rows) == 162
    assert sum(row.amount is not None for row in rows) == 152
    assert {(row.origin, row.destination, row.trip_type) for row in rows} == {
        ("ICN", "KIX", "RT_OUT"),
        ("KIX", "ICN", "RT_IN"),
    }
    assert {row.extras.get("fareCategory") for row in rows} == {
        None,
        "special",
        "discount",
        "regular",
    }
    assert all(row.pair_date is None and row.itinerary_key is None for row in rows)

    by_key = {(row.origin, row.travel_date): row for row in rows}
    special = by_key[("ICN", "2026-09-15")]
    discount = by_key[("ICN", "2026-09-12")]
    regular = by_key[("KIX", "2026-09-27")]
    assert (special.amount, special.extras["productClass"]) == (74_000, "IE")
    assert (discount.amount, discount.extras["productClass"]) == (129_900, "ID")
    assert (regular.amount, regular.extras["productClass"]) == (389_600, "IR")
    assert special.extras["limitAmount"] == 0


def test_real_response_fills_absent_dates_with_null_and_a_reason():
    rows = EastarJetAdapter(profile_dir=None).parse(_capture())
    by_key = {(row.origin, row.travel_date): row for row in rows}

    missing_return = by_key[("KIX", "2026-09-11")]
    missing_outbound = by_key[("ICN", "2026-09-21")]
    assert missing_return.amount is None
    assert missing_return.extras == {"absent_from_calendar": True}
    assert missing_outbound.amount is None
    assert missing_outbound.extras == {"absent_from_calendar": True}


def test_real_response_keeps_dates_returned_after_requested_end():
    rows = EastarJetAdapter(profile_dir=None).parse(_capture(tail=True))

    # endDate=03-09로 실제 요청했지만 서버는 같은 달 판매 끝인 03-27까지 줬다.
    assert len(rows) == 54
    assert min(row.travel_date for row in rows) == "2027-03-01"
    assert max(row.travel_date for row in rows) == "2027-03-27"
    assert all(row.amount is not None for row in rows)


def test_empty_low_fare_array_has_no_fare_without_guessing_service():
    cap = replace(_capture(), body=b'{"data":[],"errors":null}')
    with pytest.raises(NoFareError, match="판매 가능한 운임 없음"):
        EastarJetAdapter(profile_dir=None).parse(cap)


def test_missing_errors_field_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    payload.pop("errors")
    cap = replace(_capture(), body=json.dumps(payload).encode())
    with pytest.raises(ParseError, match="오류 필드"):
        EastarJetAdapter(profile_dir=None).parse(cap)


def test_missing_round_trip_direction_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    payload["data"] = [item for item in payload["data"] if item["step"] == "OUT"]
    cap = replace(_capture(), body=json.dumps(payload).encode())
    with pytest.raises(ParseError, match="왕복 방향이 불완전"):
        EastarJetAdapter(profile_dir=None).parse(cap)


def test_request_body_alias_fails_closed():
    request = json.loads(_capture().request_body)
    request["deptStationCode"] = "SEL"
    cap = replace(_capture(), request_body=json.dumps(request))
    with pytest.raises(ParseError, match="req != wire"):
        EastarJetAdapter(profile_dir=None).parse(cap)


def test_response_direction_alias_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    payload["data"][0]["deptStation"] = "SEL"
    cap = replace(_capture(), body=json.dumps(payload).encode())
    with pytest.raises(ParseError, match="req != wire"):
        EastarJetAdapter(profile_dir=None).parse(cap)


def test_non_integer_amount_in_mutated_real_response_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    payload["data"][0]["amount"] = 219_900.5
    cap = replace(_capture(), body=json.dumps(payload).encode())
    with pytest.raises(NonIntegerAmountError):
        EastarJetAdapter(profile_dir=None).parse(cap)


def test_unknown_product_class_in_mutated_real_response_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    payload["data"][0]["productClass"] = "IX"
    cap = replace(_capture(), body=json.dumps(payload).encode())
    with pytest.raises(ParseError, match="모르는 productClass"):
        EastarJetAdapter(profile_dir=None).parse(cap)


@pytest.mark.parametrize("trip_type,pos", [("OW", "KOR"), ("RT", "JPN")])
def test_out_of_scope_requests_stop_before_browser(trip_type, pos, tmp_path):
    adapter = EastarJetAdapter(profile_dir=tmp_path / "unused")
    with pytest.raises(UnsupportedRequest):
        adapter.fetch("ICN", "KIX", trip_type, pos)


class _SavedRoundTrip(EastarJetAdapter):
    def offered_routes(self):
        return self.routes()

    def routes(self):
        return [Route("ZE", "ICN", "KIX")]

    def airport_rows(self):
        # 실제 route API는 이름을 주지 않으므로 확인된 필드만 쓴다.
        return [
            {"iata": "ICN", "country": "KR"},
            {"iata": "KIX", "country": "JP"},
        ]

    def fetch(self, o, d, trip_type, pos):
        return [_capture()]


def test_runner_keeps_one_capture_and_snapshots_both_directions(conn):
    summary = runner.collect(
        conn, _SavedRoundTrip(profile_dir=None), trip_type="RT", spacing=0
    )

    assert summary["captures"] == 1
    assert summary["rows"] == 162
    assert conn.execute("SELECT count(*) FROM raw_capture").fetchone()[0] == 1
    snapshots = conn.execute(
        "SELECT origin, destination, n_dates, n_priced "
        "FROM route_snapshot ORDER BY origin, destination"
    ).fetchall()
    assert [tuple(row) for row in snapshots] == [
        ("ICN", "KIX", 81, 77),
        ("KIX", "ICN", 81, 75),
    ]


def test_runner_skips_empty_fare_window_but_keeps_its_raw(conn):
    empty_tail = replace(
        _capture(tail=True), body=b'{"data":[],"errors":null}'
    )

    class WithEmptyTail(_SavedRoundTrip):
        def fetch(self, o, d, trip_type, pos):
            return [_capture(), empty_tail]

    summary = runner.collect(
        conn, WithEmptyTail(profile_dir=None), trip_type="RT", spacing=0
    )

    assert summary["ok"] == 1
    assert summary["no_fare"] == 0
    assert summary["no_fare_captures"] == 1
    assert summary["captures"] == 2
    assert summary["rows"] == 162
    assert conn.execute("SELECT count(*) FROM raw_capture").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM price_obs").fetchone()[0] == 162
    assert conn.execute("SELECT count(*) FROM route_snapshot").fetchone()[0] == 2


# --- 노선 조사 ---------------------------------------------------------------

#: 2026-12-19 공식 예약 API departureRoute / arrivalRoute/{출발지} 응답.
ROUTE_LISTS = RAW / "eastarjet_routes_20261220.json"


def test_real_route_api_gives_korea_japan_routes():
    from ftd.eastarjet_adapter import (
        EastarJetAdapter as Adapter,
        korean_origins,
        offered_from_records,
    )

    payloads = json.loads(ROUTE_LISTS.read_text())
    departures = Adapter._route_records(payloads["departureRoute"], label="출발 공항")
    origins = korean_origins(departures)
    assert "SEL" not in origins
    arrivals = {
        origin: Adapter._route_records(payloads["arrivalRoute"][origin], label=origin)
        for origin in origins
    }
    routes, airports = offered_from_records(arrivals)
    texts = {f"{r.origin}-{r.destination}" for r in routes}

    assert len(routes) == 12
    assert {"ICN-TKS", "PUS-KMJ", "PUS-OKA"} <= texts
    # 공항 이름은 응답 필드로 확인한 적이 없어 넣지 않는다.
    assert all(set(row) == {"iata", "country"} for row in airports.values())
