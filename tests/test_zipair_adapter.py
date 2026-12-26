"""집에어 예약 화면이 쓰는 API에서 2026-12-27에 저장한 응답으로 검증한다.

달력은 받은 그대로다. 노선 fixture는 첫 화면의 공항 정보와 노선 응답에서 인천·
나리타·방콕 항목만 남긴 것이다.
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

import pytest

from ftd.adapter import (
    AdapterError,
    BotChallengeError,
    CarrierAdapter,
    NoFareError,
    ParseError,
    RawCapture,
    Route,
    airport_time,
)
from ftd.zipair_adapter import (
    CALENDAR_URL,
    PASSENGERS,
    ZipairAdapter,
    check_clock,
    offered_from_site,
)

RAW = Path(__file__).parent / "fixtures" / "raw"
SITE = json.loads((RAW / "zipair_routes_20261227.json").read_text())
TZ = {"ICN": "Asia/Seoul", "NRT": "Asia/Tokyo"}
STATUS = {
    o: json.loads((RAW / f"zipair_status_{o.lower()}{d.lower()}_20261227.json").read_text())
    for o, d in (("ICN", "NRT"), ("NRT", "ICN"))
}


def _capture(o="ICN", d="NRT", body: bytes | None = None, tz=None, **query) -> RawCapture:
    wire = {**PASSENGERS, "routes": f"{o},{d}", "currency": "KRW", "language": "ko",
            "departureDateFrom": "2026-12-26", "departureDateTo": "2027-06-24", **query}
    context = {"leg": "RT_OUT" if o == "ICN" else "RT_IN", "tz": tz or TZ[o]}
    return RawCapture(
        carrier="ZG", endpoint="calendar_rt", captured_at="2026-12-26T19:56:47Z",
        request_url=f"{CALENDAR_URL}?{urlencode(wire)}#{urlencode(context)}",
        req_origin=o, req_destination=d, req_trip_type="RT", req_pos="KOR",
        req_currency="KRW", req_date_from="2026-12-27", req_date_to="2027-06-24",
        parser_version=ZipairAdapter.parser_version, http_status=200,
        content_type="application/json",
        body=body or (RAW / f"zipair_{(o + d).lower()}_rt_20261227.json").read_bytes(),
    )


def _edited(edit, o="ICN", d="NRT") -> RawCapture:
    payload = json.loads(_capture(o, d).body)
    edit(payload["data"])
    return _capture(o, d, body=json.dumps(payload).encode())


def _as_if_local(times: dict) -> None:
    """서버가 현지 시각에 Z만 붙여 주기 시작한 상황을 만든다."""
    for key in times:
        local = airport_time(times[key], "Asia/Tokyo")
        times[key] = local.strftime("%Y-%m-%dT%H:%M:%S.000Z")


@pytest.fixture
def adapter():
    return ZipairAdapter(profile_dir=None)


def test_adapter_satisfies_protocol(adapter):
    assert isinstance(adapter, CarrierAdapter)


def test_offered_routes_are_direct_korea_to_japan_only():
    routes, airports = offered_from_site(SITE["airportInfo"], SITE)
    assert routes == [Route("ZG", "ICN", "NRT")]
    assert airports["NRT"] == {
        "iata": "NRT", "name": "도쿄(나리타)", "country": "JP", "tz": "Asia/Tokyo"}
    assert airports["ICN"]["tz"] == "Asia/Seoul"


def test_changed_route_structure_stops():
    with pytest.raises(AdapterError, match="구조"):
        offered_from_site(SITE["airportInfo"], {"items": []})


# --- 날짜 ---------------------------------------------------------------


@pytest.mark.parametrize("utc, tz, local", [
    # 2026-12-27 운항 정보 화면에 08:55 / 10:55, 달력 화면에 13:05로 보인 편들
    ("2026-12-26T23:55:00.000Z", "Asia/Tokyo", "2026-12-27 08:55"),
    ("2026-12-27T01:55:00.000Z", "Asia/Tokyo", "2026-12-27 10:55"),
    ("2027-01-26T04:05:00.000Z", "Asia/Seoul", "2027-01-26 13:05"),
    ("2026-12-31T23:55:00.000Z", "Asia/Tokyo", "2027-01-01 08:55"),
])
def test_airport_time_gives_the_local_departure(utc, tz, local):
    assert f"{airport_time(utc, tz):%Y-%m-%d %H:%M}" == local


@pytest.mark.parametrize("text", [
    "2026-12-27T08:55:00", "2026-12-27T08:55:00+09:00", "2026-12-27", "", None,
    "2026-13-27T08:55:00Z",
])
def test_airport_time_refuses_anything_not_marked_utc(text):
    with pytest.raises(ParseError):
        airport_time(text, "Asia/Tokyo")


def test_airport_time_refuses_unknown_zone():
    with pytest.raises(ParseError):
        airport_time("2026-12-26T23:55:00.000Z", "Asia/Nowhere")


@pytest.mark.parametrize("o, d", [("ICN", "NRT"), ("NRT", "ICN")])
def test_clock_check_accepts_real_utc_times(o, d):
    assert check_clock(STATUS[o], o, d, date(2026, 12, 27), TZ[o]) == 2


def test_clock_check_stops_when_times_become_local():
    payload = copy.deepcopy(STATUS["ICN"])
    for flight in payload["flights"]:
        _as_if_local(flight["scheduledDepartureArrivalDateTime"])
    with pytest.raises(ParseError, match="UTC가 아닐"):
        check_clock(payload, "ICN", "NRT", date(2026, 12, 27), "Asia/Seoul")


def test_clock_check_stops_when_conversion_is_missing():
    with pytest.raises(ParseError, match="UTC가 아닐"):
        check_clock(STATUS["NRT"], "NRT", "ICN", date(2026, 12, 27), "UTC")


def test_calendar_stops_when_times_become_local(adapter):
    def edit(data):
        for item in data:
            _as_if_local(item["flight"]["scheduledDepartureDateTime"])
    with pytest.raises(ParseError, match="UTC가 아닐"):
        adapter.parse(_edited(edit))


def test_calendar_stops_with_wrong_zone(adapter):
    with pytest.raises(ParseError, match="UTC가 아닐"):
        adapter.parse(_capture("NRT", "ICN", tz="UTC"))


def test_return_calendar_matches_the_dates_on_the_booking_screen(adapter):
    rows = {r.travel_date: r for r in adapter.parse(_capture("NRT", "ICN"))}
    # 귀국편 날짜 선택 화면에 2026-12-27에 보인 값
    for day, amount in {"2027-01-02": 212865, "2027-01-04": 372557, "2027-01-07": 130861,
                        "2027-01-30": 286237, "2027-02-01": 251709, "2027-02-09": None,
                        "2027-03-29": 238761, "2027-03-31": 221497}.items():
        assert rows[day].amount == amount, day
    # 화면은 월별로 물어 08:55편을 놓친다. 한 번에 받으면 보인다.
    assert rows["2027-01-01"].amount == 230129
    assert rows["2027-01-01"].extras["firstDeparture"] == "2027-01-01T08:55:00+09:00"


def test_days_cut_by_utc_at_the_edge_are_dropped(adapter):
    raw = json.loads(_capture("NRT", "ICN").body)["data"]
    last = raw[-1]["flight"]["scheduledDepartureDateTime"]["earliestDepartureDate"]
    assert last == "2027-06-24T23:55:00.000Z"      # 현지로는 25일이다
    rows = adapter.parse(_capture("NRT", "ICN"))
    assert rows[-1].travel_date == "2027-06-24"
    assert len(rows) == len(raw) - 1 == 177


# --- 가격과 요청 축 -------------------------------------------------------


def test_outbound_rows(adapter):
    rows = {r.travel_date: r for r in adapter.parse(_capture())}
    assert len(rows) == 179
    row = rows["2027-01-26"]
    assert (row.amount, row.trip_type, row.currency, row.price_kind) == (
        162000, "RT_OUT", "KRW", "calendar")
    assert {r.trip_type for r in adapter.parse(_capture("NRT", "ICN"))} == {"RT_IN"}


def test_sold_out_standard_is_null_and_full_flat_stays_in_extras(adapter):
    row = next(r for r in adapter.parse(_capture()) if r.travel_date == "2027-01-03")
    assert row.amount is None
    assert row.extras["fullFlatAmount"] == 595000


def test_all_sold_out_or_empty_is_no_fare(adapter):
    def sell_out(data):
        for item in data:
            item["amounts"]["original"]["standardAmount"] = "0"
    for cap in (_edited(sell_out), _capture(body=b'{"data":[]}')):
        with pytest.raises(NoFareError):
            adapter.parse(cap)


@pytest.mark.parametrize("value", ["162000.5", "-1", "", None, 162000])
def test_unexpected_amount_stops(adapter, value):
    def edit(data):
        data[30]["amounts"]["original"]["standardAmount"] = value
    with pytest.raises(ParseError, match="standardAmount"):
        adapter.parse(_edited(edit))


def test_yen_amounts_stop(adapter):
    """2026-12-27 실측: 1월 7일 귀국편은 원화 130861, 엔화 15160이었다."""
    def edit(data):
        for item in data:
            if item["amounts"]["original"]["standardAmount"] == "130861":
                item["amounts"]["original"]["standardAmount"] = "15160"
    with pytest.raises(ParseError, match="통화"):
        adapter.parse(_edited(edit, "NRT", "ICN"))


def test_duplicate_day_stops(adapter):
    with pytest.raises(ParseError, match="두 번"):
        adapter.parse(_edited(lambda data: data.append(data[5])))


def test_wrong_wire_route_or_query_stops(adapter):
    with pytest.raises(ParseError, match="req != wire"):
        adapter.parse(_capture(body=_capture("NRT", "ICN").body))
    with pytest.raises(ParseError, match="req != wire"):
        adapter.parse(_capture(currency="JPY"))


@pytest.mark.parametrize("change, error", [
    ({"http_status": 400, "body": b""}, ParseError),
    ({"http_status": 403}, BotChallengeError),
    ({"body": b"<html></html>"}, ParseError),
    ({"body": b'{"items":[]}'}, ParseError),
])
def test_bad_response_stops(adapter, change, error):
    with pytest.raises(error):
        adapter.parse(replace(_capture(), **change))
