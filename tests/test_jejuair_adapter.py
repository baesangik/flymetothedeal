"""제주항공 Chrome 달력에서 직접 저장한 왕복 응답으로 검증한다."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

import pytest

from ftd import runner
from ftd.adapter import (
    CarrierAdapter,
    NoServiceError,
    NonIntegerAmountError,
    ParseError,
    RawCapture,
    Route,
)
from ftd.jejuair_adapter import (
    JejuAirAdapter,
    UnsupportedRequest,
    _calendar_search_months,
)

RAW = Path(__file__).parent / "fixtures" / "raw"
CALENDAR = RAW / "jejuair_icnkix_rt_20260909.json"


def _capture() -> RawCapture:
    request = {
        "tripRoute": [
            {
                "searchStartDate": "2026-09-01",
                "originAirport": "ICN",
                "destinationAirport": "KIX",
            },
            {
                "searchStartDate": "2026-09-01",
                "originAirport": "KIX",
                "destinationAirport": "ICN",
            },
        ],
        "passengers": [{"type": "ADT", "count": "1"}],
    }
    return RawCapture(
        carrier="7C",
        endpoint="calendar_rt",
        captured_at="2026-09-09T13:32:21Z",
        request_url=(
            "https://sec.jejuair.net/ko/ibe/booking/"
            "searchlowestFareCalendar.json"
        ),
        request_method="POST",
        request_body=urlencode(
            {
                "lowestFareCalendar": json.dumps(
                    request, ensure_ascii=False, separators=(",", ":")
                ),
                "pageId": "0000000127",
            }
        ),
        req_origin="ICN",
        req_destination="KIX",
        req_trip_type="RT",
        req_pos="KOR",
        req_currency="KRW",
        req_date_from="2026-09-09",
        req_date_to="2026-10-31",
        parser_version=JejuAirAdapter.parser_version,
        http_status=200,
        content_type="application/json",
        body=CALENDAR.read_bytes(),
    )


def test_satisfies_carrier_adapter_protocol_without_starting_browser(tmp_path):
    adapter = JejuAirAdapter(profile_dir=tmp_path / "profile")
    assert isinstance(adapter, CarrierAdapter)


def test_180_day_ui_navigation_moves_one_month_at_a_time():
    assert _calendar_search_months(date(2026, 9, 9), 180) == [
        date(2026, 9, 1),
        date(2026, 10, 1),
        date(2026, 11, 1),
        date(2026, 12, 1),
        date(2027, 1, 1),
        date(2027, 2, 1),
        date(2027, 3, 1),
    ]


def test_empty_success_response_is_ui_no_delta_not_no_service():
    class Response:
        status = 200

        @staticmethod
        def json():
            return {"code": "0000", "message": "SUCCESS", "data": {}}

    assert JejuAirAdapter._calendar_response_state(Response()) == "empty"


def test_parse_real_response_splits_both_directions_and_sums_total():
    rows = JejuAirAdapter(profile_dir=None).parse(_capture())

    assert len(rows) == 106
    assert {r.trip_type for r in rows} == {"RT_OUT", "RT_IN"}
    assert {(r.origin, r.destination, r.trip_type) for r in rows} == {
        ("ICN", "KIX", "RT_OUT"),
        ("KIX", "ICN", "RT_IN"),
    }
    assert min(r.travel_date for r in rows) == "2026-09-09"
    assert max(r.travel_date for r in rows) == "2026-10-31"

    by_key = {(r.origin, r.destination, r.travel_date): r for r in rows}
    outgoing = by_key[("ICN", "KIX", "2026-09-10")]
    incoming = by_key[("KIX", "ICN", "2026-09-18")]
    assert outgoing.amount == 139_400
    assert outgoing.extras["fareAmount"] == 59_000
    assert outgoing.extras["taxesAndFeesAmount"] == 80_400
    assert incoming.amount == 355_200


def test_real_response_preserves_closed_day_as_null_not_no_service():
    rows = JejuAirAdapter(profile_dir=None).parse(_capture())
    closed = next(
        row for row in rows
        if row.origin == "ICN" and row.travel_date == "2026-09-23"
    )
    assert closed.amount is None
    assert closed.extras["noFlights"] is False


def test_all_explicit_no_flights_is_no_service():
    payload = json.loads(CALENDAR.read_bytes())
    for item in payload["data"]["lowfares"]["lowFareDateMarkets"]:
        item.pop("lowestFareAmount", None)
        item["noFlights"] = True
    cap = replace(_capture(), body=json.dumps(payload).encode())

    with pytest.raises(NoServiceError, match="모든 달력 행"):
        JejuAirAdapter(profile_dir=None).parse(cap)


def test_wire_direction_alias_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    payload["data"]["lowfares"]["lowFareDateMarkets"][0]["origin"] = "SEL"
    cap = replace(_capture(), body=json.dumps(payload).encode())

    with pytest.raises(ParseError, match="req != wire"):
        JejuAirAdapter(profile_dir=None).parse(cap)


def test_non_integer_component_in_mutated_real_response_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    market = next(
        item for item in payload["data"]["lowfares"]["lowFareDateMarkets"]
        if "lowestFareAmount" in item
    )
    market["lowestFareAmount"]["fareAmount"] = 1_000.5
    cap = replace(_capture(), body=json.dumps(payload).encode())

    with pytest.raises(NonIntegerAmountError):
        JejuAirAdapter(profile_dir=None).parse(cap)


def test_missing_one_direction_date_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    markets = payload["data"]["lowfares"]["lowFareDateMarkets"]
    payload["data"]["lowfares"]["lowFareDateMarkets"] = [
        item for item in markets
        if not (
            item["origin"] == "ICN"
            and item["departureDate"].startswith("2026-09-10")
        )
    ]
    cap = replace(_capture(), body=json.dumps(payload).encode())

    with pytest.raises(ParseError, match="날짜 범위 불완전"):
        JejuAirAdapter(profile_dir=None).parse(cap)


@pytest.mark.parametrize("trip_type,pos", [("OW", "KOR"), ("RT", "JPN")])
def test_out_of_scope_requests_stop_before_browser(trip_type, pos, tmp_path):
    adapter = JejuAirAdapter(profile_dir=tmp_path / "unused")
    with pytest.raises(UnsupportedRequest):
        adapter.fetch("ICN", "KIX", trip_type, pos)


class _SavedRoundTrip(JejuAirAdapter):
    """네트워크 대신 위 실제 응답 하나를 넘기는 러너 배선용 어댑터."""

    def routes(self):
        return [Route("7C", "ICN", "KIX")]

    def airport_rows(self):
        return [
            {"iata": "ICN", "name": "서울(인천)", "country": "KR"},
            {"iata": "KIX", "name": "오사카(간사이)", "country": "JP"},
        ]

    def fetch(self, o, d, trip_type, pos):
        return [_capture()]


def test_runner_keeps_one_raw_capture_but_snapshots_both_directions(conn):
    summary = runner.collect(
        conn, _SavedRoundTrip(profile_dir=None), trip_type="RT", spacing=0
    )

    assert summary["captures"] == 1
    assert summary["rows"] == 106
    assert conn.execute("SELECT count(*) FROM raw_capture").fetchone()[0] == 1
    snapshots = conn.execute(
        "SELECT origin, destination, n_dates, n_priced "
        "FROM route_snapshot ORDER BY origin, destination"
    ).fetchall()
    assert [tuple(row) for row in snapshots] == [
        ("ICN", "KIX", 53, 50),
        ("KIX", "ICN", 53, 52),
    ]


def test_one_no_service_month_does_not_hide_later_operating_month(conn):
    payload = json.loads(CALENDAR.read_bytes())
    for item in payload["data"]["lowfares"]["lowFareDateMarkets"]:
        item.pop("lowestFareAmount", None)
        item["noFlights"] = True
    no_service = replace(_capture(), body=json.dumps(payload).encode())

    class Partial(_SavedRoundTrip):
        def fetch(self, o, d, trip_type, pos):
            return [no_service, _capture()]

    summary = runner.collect(
        conn, Partial(profile_dir=None), trip_type="RT", spacing=0
    )

    assert summary["ok"] == 1
    assert summary["no_service"] == 0
    assert summary["rows"] == 106
