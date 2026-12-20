"""트리니티항공 일반 Chrome에서 직접 저장한 왕복 달력 응답으로 검증한다."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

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
from ftd.trinity_adapter import TrinityAirwaysAdapter, UnsupportedRequest

RAW = Path(__file__).parent / "fixtures" / "raw"
CALENDAR = RAW / "trinity_icnkix_rt_20260910.json"
#: 2026-09-10 수집을 중단시킨 실제 응답. 당일(20260910) 양방향이 soldOut=N인데
#: 운임/총액 0, 운임종류 빈 문자열로 왔다.
CALENDAR_CJJ = RAW / "trinity_cjjkix_rt_20260910.json"
#: 2026-09-13 02:44 KST 실패 raw. 요청 시작일 09-13보다 서버 응답의 날짜 맵이
#: 하루 앞선 09-12부터 시작했다.
CALENDAR_CJJ_FUK_BOUNDARY = RAW / "trinity_cjjfuk_rt_20260913.json"


def _capture() -> RawCapture:
    return RawCapture(
        carrier="TW",
        endpoint="calendar_rt",
        captured_at="2026-09-10T01:00:00Z",
        request_url=(
            "https://www.trinityairways.com/ajax/booking/getLowestFare"
        ),
        request_method="POST",
        request_body=(
            "tripType=RT&bookingType=HI&currency=KRW&depAirport=ICN&"
            "arrAirport=KIX&baseDeptAirportCode=ICN"
        ),
        req_origin="ICN",
        req_destination="KIX",
        req_trip_type="RT",
        req_pos="KOR",
        req_currency="KRW",
        req_date_from="2026-09-10",
        req_date_to="2027-03-28",
        parser_version=TrinityAirwaysAdapter.parser_version,
        http_status=200,
        content_type="application/json",
        body=CALENDAR.read_bytes(),
    )


def _capture_cjj() -> RawCapture:
    return replace(
        _capture(),
        request_body=(
            "tripType=RT&bookingType=HI&currency=KRW&depAirport=CJJ&"
            "arrAirport=KIX&baseDeptAirportCode=CJJ"
        ),
        req_origin="CJJ",
        req_destination="KIX",
        body=CALENDAR_CJJ.read_bytes(),
    )


def test_no_sellable_fare_is_null_not_a_parse_error():
    """총액 0 + 운임종류 없음은 "그날 팔 운임이 없다"는 사이트의 표시다.

    2026-09-10 수집은 여기서 ``판매 가능 총액=0``으로 중단됐다. 매진 플래그만
    보면 CJJ->KIX 당일분이 "판매 가능한 0원"이 되기 때문이다. 실측 계약은
    총액 0 <-> 운임종류 없음이다.
    """
    rows = TrinityAirwaysAdapter(profile_dir=None).parse(_capture_cjj())

    today = [row for row in rows if row.travel_date == "2026-09-10"]
    assert len(today) == 2                       # 양방향
    assert all(row.amount is None for row in today)
    assert all(row.extras["fareType"] is None for row in today)
    assert all(row.extras["soldOut"] is False for row in today)
    # 0원이 값으로 새어 들어가지 않는다. 나머지 날짜는 그대로 가격이 붙는다.
    assert all(row.amount != 0 for row in rows)
    assert sum(1 for row in rows if row.amount is not None) > 300


def test_zero_total_with_a_fare_type_still_fails_closed():
    """운임종류가 있는데 총액이 0이면 실측 계약이 깨진 것이다."""
    payload = json.loads(CALENDAR_CJJ.read_bytes())
    key = "20260910"
    fields = payload["OW"][key].split("|")
    fields[9] = "SmartFare"
    payload["OW"][key] = "|".join(fields)
    cap = replace(_capture_cjj(), body=json.dumps(payload).encode())

    with pytest.raises(ParseError, match="운임종류"):
        TrinityAirwaysAdapter(profile_dir=None).parse(cap)


def test_satisfies_carrier_adapter_protocol_without_starting_browser(tmp_path):
    adapter = TrinityAirwaysAdapter(profile_dir=tmp_path / "profile")
    assert isinstance(adapter, CarrierAdapter)


def test_parse_real_response_splits_directions_and_uses_tax_inclusive_total():
    rows = TrinityAirwaysAdapter(profile_dir=None).parse(_capture())

    assert len(rows) == 400
    assert {row.trip_type for row in rows} == {"RT_OUT", "RT_IN"}
    assert {(row.origin, row.destination, row.trip_type) for row in rows} == {
        ("ICN", "KIX", "RT_OUT"),
        ("KIX", "ICN", "RT_IN"),
    }
    assert min(row.travel_date for row in rows) == "2026-09-10"
    assert max(row.travel_date for row in rows) == "2027-03-28"
    assert all(row.pair_date is None and row.itinerary_key is None for row in rows)

    by_key = {(row.origin, row.travel_date): row for row in rows}
    outgoing = by_key[("ICN", "2026-09-15")]
    incoming = by_key[("KIX", "2026-09-22")]
    assert outgoing.amount == 95_200
    assert outgoing.extras["fareAmount"] == 35_000
    assert outgoing.extras["fareType"] == "EventFare"
    assert incoming.amount == 118_730


def test_real_response_discards_dates_before_capture_window():
    cap = replace(
        _capture(),
        captured_at="2026-09-12T17:44:41Z",
        request_body=(
            "tripType=RT&bookingType=HI&currency=KRW&depAirport=CJJ&"
            "arrAirport=FUK&baseDeptAirportCode=CJJ"
        ),
        req_origin="CJJ",
        req_destination="FUK",
        req_date_from="2026-09-13",
        body=CALENDAR_CJJ_FUK_BOUNDARY.read_bytes(),
    )

    rows = TrinityAirwaysAdapter(profile_dir=None).parse(cap)

    assert len(rows) == 197 * 2
    assert min(row.travel_date for row in rows) == "2026-09-13"
    assert max(row.travel_date for row in rows) == "2027-03-28"
    assert "2026-09-12" not in {row.travel_date for row in rows}


def test_date_after_capture_window_still_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    for direction in ("OW", "RT"):
        raw = payload[direction].pop("20270328")
        fields = raw.split("|")
        fields[0] = "20270329"
        payload[direction]["20270329"] = "|".join(fields)
    cap = replace(_capture(), body=json.dumps(payload).encode())

    with pytest.raises(ParseError, match="뒤로 넘친다"):
        TrinityAirwaysAdapter(profile_dir=None).parse(cap)


def test_real_response_preserves_sold_out_and_non_operating_days_as_null():
    rows = TrinityAirwaysAdapter(profile_dir=None).parse(_capture())
    by_key = {(row.origin, row.travel_date): row for row in rows}

    sold_out = by_key[("ICN", "2026-09-23")]
    non_operating = by_key[("ICN", "2027-03-28")]
    assert sold_out.amount is None
    assert sold_out.extras["soldOut"] is True
    assert sold_out.extras["flightOperating"] is True
    assert non_operating.amount is None
    assert non_operating.extras["flightOperating"] is False


def test_explicit_all_non_operating_is_no_service():
    payload = json.loads(CALENDAR.read_bytes())
    for direction in ("OW", "RT"):
        for key, raw in payload[direction].items():
            fields = raw.split("|")
            fields[5] = "N"
            payload[direction][key] = "|".join(fields)
    cap = replace(_capture(), body=json.dumps(payload).encode())

    with pytest.raises(NoServiceError, match="모든 달력 행"):
        TrinityAirwaysAdapter(profile_dir=None).parse(cap)


def test_sale_paused_is_observed_as_null_not_no_service():
    payload = json.loads(CALENDAR.read_bytes())
    payload["routeSaleYnMap"] = {"ICN_KIX": "N", "KIX_ICN": "N"}
    cap = replace(_capture(), body=json.dumps(payload).encode())

    rows = TrinityAirwaysAdapter(profile_dir=None).parse(cap)
    assert len(rows) == 400
    assert all(row.amount is None for row in rows)
    assert all(row.extras["routeSaleYn"] == "N" for row in rows)


def test_wire_direction_alias_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    key = next(iter(payload["OW"]))
    fields = payload["OW"][key].split("|")
    fields[1] = "SEL"
    payload["OW"][key] = "|".join(fields)
    cap = replace(_capture(), body=json.dumps(payload).encode())

    with pytest.raises(ParseError, match="req != wire"):
        TrinityAirwaysAdapter(profile_dir=None).parse(cap)


def test_non_integer_total_in_mutated_real_response_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    key = next(iter(payload["OW"]))
    fields = payload["OW"][key].split("|")
    fields[8] = "95200.5"
    payload["OW"][key] = "|".join(fields)
    cap = replace(_capture(), body=json.dumps(payload).encode())

    with pytest.raises(NonIntegerAmountError):
        TrinityAirwaysAdapter(profile_dir=None).parse(cap)


def test_missing_date_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    payload["OW"].pop("20260915")
    cap = replace(_capture(), body=json.dumps(payload).encode())

    with pytest.raises(ParseError, match="날짜 범위 불완전"):
        TrinityAirwaysAdapter(profile_dir=None).parse(cap)


@pytest.mark.parametrize("trip_type,pos", [("OW", "KOR"), ("RT", "JPN")])
def test_out_of_scope_requests_stop_before_browser(trip_type, pos, tmp_path):
    adapter = TrinityAirwaysAdapter(profile_dir=tmp_path / "unused")
    with pytest.raises(UnsupportedRequest):
        adapter.fetch("ICN", "KIX", trip_type, pos)


class _SavedRoundTrip(TrinityAirwaysAdapter):
    def offered_routes(self):
        return self.routes()

    def routes(self):
        return [Route("TW", "ICN", "KIX")]

    def airport_rows(self):
        return [
            {"iata": "ICN", "name": "서울/인천", "country": "KR"},
            {"iata": "KIX", "name": "오사카/간사이", "country": "JP"},
        ]

    def fetch(self, o, d, trip_type, pos):
        return [_capture()]


def test_runner_keeps_one_capture_and_snapshots_both_directions(conn):
    summary = runner.collect(
        conn, _SavedRoundTrip(profile_dir=None), trip_type="RT", spacing=0
    )

    assert summary["captures"] == 1
    assert summary["rows"] == 400
    assert conn.execute("SELECT count(*) FROM raw_capture").fetchone()[0] == 1
    snapshots = conn.execute(
        "SELECT origin, destination, n_dates, n_priced "
        "FROM route_snapshot ORDER BY origin, destination"
    ).fetchall()
    assert [tuple(row) for row in snapshots] == [
        ("ICN", "KIX", 200, 197),
        ("KIX", "ICN", 200, 199),
    ]


def test_all_non_operating_is_recorded_in_both_directions(conn):
    """OW/RT 맵이 한 응답에 함께 오므로 비운항 판정도 두 방향의 관측이다."""
    payload = json.loads(CALENDAR.read_bytes())
    for direction in ("OW", "RT"):
        for key, raw in payload[direction].items():
            fields = raw.split("|")
            fields[5] = "N"
            payload[direction][key] = "|".join(fields)
    no_service = replace(_capture(), body=json.dumps(payload).encode())

    class Grounded(_SavedRoundTrip):
        def fetch(self, o, d, trip_type, pos):
            return [no_service]

    summary = runner.collect(conn, Grounded(profile_dir=None), trip_type="RT", spacing=0)

    assert summary["no_service"] == 1 and summary["rows"] == 0
    snapshots = conn.execute(
        "SELECT origin, destination, is_operating FROM route_snapshot "
        "ORDER BY origin, destination"
    ).fetchall()
    assert [tuple(row) for row in snapshots] == [
        ("ICN", "KIX", 0),
        ("KIX", "ICN", 0),
    ]


#: 2026-12-19 실제 PUS-CTS 응답. 일본 판매 종료일(2027-10-31)보다 이른
#: 2027-10-18에서 양방향 모두 끝났다.
SALE_END = RAW / "trinity_puscts_rt_20261220_saleend.json"


def test_real_route_sale_ending_before_japan_sale_end_is_accepted():
    cap = replace(
        _capture(),
        captured_at="2026-12-19T17:30:12Z",
        request_body=(
            "tripType=RT&bookingType=HI&currency=KRW&depAirport=PUS&"
            "arrAirport=CTS&baseDeptAirportCode=PUS"
        ),
        req_origin="PUS",
        req_destination="CTS",
        req_date_from="2026-12-20",
        req_date_to="2027-10-31",
        body=SALE_END.read_bytes(),
    )
    rows = TrinityAirwaysAdapter(profile_dir=None).parse(cap)

    for trip_type in ("RT_OUT", "RT_IN"):
        dates = sorted(r.travel_date for r in rows if r.trip_type == trip_type)
        assert dates[0] == "2026-12-20"
        assert dates[-1] == "2027-10-18"
        assert len(dates) == 303


# --- 노선 조사 ---------------------------------------------------------------

#: 2026-12-19 메인 화면 ``AirportLayerUtil.init`` 응답 그대로.
AIRPORT_CONFIG = RAW / "trinity_airport_config_20261220.json"


def test_real_airport_config_gives_direct_korea_japan_routes():
    from datetime import date

    from ftd.trinity_adapter import offered_from_config

    config = json.loads(AIRPORT_CONFIG.read_text())
    routes, airports, horizon = offered_from_config(config)
    texts = {f"{r.origin}-{r.destination}" for r in routes}

    assert len(routes) == 22
    assert {"ICN-NGO", "ICN-UKB", "PUS-HND", "TAE-CTS"} <= texts
    assert all(airports[r.origin]["country"] == "KR" for r in routes)
    assert all(airports[r.destination]["country"] == "JP" for r in routes)
    assert horizon == date(2027, 10, 31)
