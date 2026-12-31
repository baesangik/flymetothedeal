"""에어로케이 예약 화면이 쓰는 API에서 2026-12-27에 저장한 응답으로 검증한다."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode

import pytest

from ftd import aerok_adapter
from ftd.adapter import (
    AdapterError,
    BotChallengeError,
    CarrierAdapter,
    NoFareError,
    NonIntegerAmountError,
    ParseError,
    RawCapture,
    Route,
    UnsupportedRequest,
)
from ftd.aerok_adapter import FARE_URL, AeroKAdapter, offered_from_pairs, windows

RAW = Path(__file__).parent / "fixtures" / "raw"
PAIRS = json.loads((RAW / "aerok_routes_20261227.json").read_text())
NOT_FOUND = (RAW / "aerok_cjjibr_rt_20270126_notfound.json").read_bytes()


def _capture(d="KIX", base="2027-01-26", fixture=None, body=None, status=200,
             fragment="", **query) -> RawCapture:
    day = date.fromisoformat(base)
    wire = {"Origin": "CJJ", "Destination": d, "TripType": "RT", "PointOfPurchase": "KR",
            "DepartureDate": base, "ReturnDate": base, "BestFareNegativeDaysOut": "30",
            "BestFarePossitiveDaysOut": "30", **query}
    fixture = fixture or f"aerok_cjj{d.lower()}_rt_{base.replace('-', '')}.json"
    return RawCapture(
        carrier="RF", endpoint="calendar_rt", captured_at="2026-12-26T20:25:00Z",
        request_url=f"{FARE_URL}?{urlencode(wire)}{fragment}", request_method="POST",
        req_origin="CJJ", req_destination=d, req_trip_type="RT", req_pos="KOR",
        req_currency="KRW", req_date_from=(day - timedelta(days=30)).isoformat(),
        req_date_to=(day + timedelta(days=30)).isoformat(),
        parser_version=AeroKAdapter.parser_version, http_status=status,
        content_type="application/json",
        body=body if body is not None else (RAW / fixture).read_bytes(),
    )


def _edited(edit) -> RawCapture:
    payload = json.loads(_capture().body)
    edit(payload["AirAvailabilityRS"])
    return _capture(body=json.dumps(payload).encode())


@pytest.fixture
def adapter():
    return AeroKAdapter(profile_dir=None)


def test_adapter_satisfies_protocol(adapter):
    assert isinstance(adapter, CarrierAdapter)


def test_offered_routes_are_round_trips_from_korea_to_japan():
    routes, airports = offered_from_pairs(PAIRS)
    assert {r.origin for r in routes} == {"CJJ"}
    assert {r.destination for r in routes} == {
        "KIX", "CTS", "KKJ", "UKB", "NGO", "OBO", "FUK", "MYJ", "OKA", "KMJ", "HIJ",
        "NRT", "IBR"}
    assert len(routes) == 13
    assert airports["KIX"] == {"iata": "KIX", "name": "오사카/간사이", "country": "JP"}


def test_route_without_a_return_leg_is_not_offered():
    pairs = [p for p in PAIRS["RetrieveOandDPairsRS"]["OandDPairs"]
             if p["Origin"]["AirportCode"] != "KIX"]
    routes, _ = offered_from_pairs({"RetrieveOandDPairsRS": {"OandDPairs": pairs}})
    assert len(routes) == 12 and Route("RF", "CJJ", "KIX") not in routes


def test_changed_route_structure_stops():
    with pytest.raises(AdapterError):
        offered_from_pairs({"RetrieveOandDPairsRS": {}})


def test_windows_are_contiguous():
    result = windows(date(2026, 12, 27))
    assert result[0] == (date(2026, 12, 27), date(2027, 1, 26), date(2027, 2, 25))
    assert all(b[0] - a[2] == timedelta(days=1) for a, b in zip(result, result[1:]))


def test_parse_reads_both_directions(adapter):
    rows = adapter.parse(_capture())
    assert Counter((r.origin, r.destination, r.trip_type) for r in rows) == {
        ("CJJ", "KIX", "RT_OUT"): 61, ("KIX", "CJJ", "RT_IN"): 61}
    first = {r.trip_type: r for r in rows if r.travel_date == "2026-12-27"}
    assert first["RT_OUT"].amount == 162600 and first["RT_IN"].amount == 374800
    assert {(r.currency, r.point_of_sale, r.price_kind) for r in rows} == {
        ("KRW", "KOR", "calendar")}
    assert len({r.key() for r in rows}) == len(rows)


def test_negative_prices_become_null_with_the_reason(adapter):
    rows = adapter.parse(_capture("KMJ"))
    assert Counter(r.extras.get("noPrice") for r in rows if r.trip_type == "RT_IN") == {
        "no_flight": 35, "sold_out": 1, None: 25}
    assert all((r.amount is None) == ("noPrice" in r.extras) for r in rows)


def test_window_may_end_early_when_sales_end(adapter):
    rows = adapter.parse(
        _capture(base="2027-03-28", fixture="aerok_cjjkix_rt_20270328_saleend.json"))
    assert max(r.travel_date for r in rows if r.trip_type == "RT_OUT") == "2027-04-02"


def _past_days(edit=lambda rs: None) -> RawCapture:
    """지난 날짜가 뒤에 섞여 온 2026-12-31 실제 응답."""
    payload = json.loads((RAW / "aerok_cjjobo_rt_20270401_pastdays.json").read_text())
    edit(payload["AirAvailabilityRS"])
    return _capture("OBO", base="2027-04-01", body=json.dumps(payload).encode())


def test_past_days_without_flights_are_dropped(adapter):
    cap = _past_days()
    start, end = date(2027, 3, 2), date(2027, 5, 1)
    items = json.loads(cap.body)["AirAvailabilityRS"]["arrivalBestFareInfo"]
    rows = adapter._leg_rows(cap, items, "OBO", "CJJ", "RT_IN", start, end)
    assert len(items) == 7
    assert [r.travel_date for r in rows] == ["2027-03-02", "2027-03-03"]
    with pytest.raises(NoFareError):   # 이 응답에는 가격이 있는 날이 없다
        adapter.parse(cap)


@pytest.mark.parametrize("change", [
    {"BestFare": "100000.0", "Currency": "KRW"},   # 지난 날짜에 가격이 있다
    {"BestFare": "-2.0"},
    {"FlightDate": "05-MAR-2027"},                 # 기간 안에서 날짜가 끊긴다
])
def test_other_broken_days_still_stop(adapter, change):
    with pytest.raises(ParseError):
        adapter.parse(_past_days(lambda rs: rs["arrivalBestFareInfo"][-1].update(change)))


def test_flight_not_found_is_no_fare_not_no_service(adapter):
    with pytest.raises(NoFareError):
        adapter.parse(_capture("IBR", body=NOT_FOUND, status=400))


def test_flight_not_found_in_every_window_stops(adapter):
    with pytest.raises(ParseError, match="모든 기간"):
        adapter.parse(
            _capture("IBR", body=NOT_FOUND, status=400, fragment="#all_windows_empty"))


@pytest.mark.parametrize("status, body, error", [
    (400, b'{"code":"10001","message_id":"res_msg_001"}', ParseError),  # 토큰 없음(실제 응답)
    (403, b"", BotChallengeError),
    (200, NOT_FOUND, ParseError),
    (200, b"<html>", ParseError),
])
def test_other_errors_stop(adapter, status, body, error):
    with pytest.raises(error):
        adapter.parse(_capture(status=status, body=body))


@pytest.mark.parametrize("change, error", [
    ({"BestFare": "-3.0"}, ParseError),
    ({"BestFare": "0.0"}, ParseError),
    ({"BestFare": None}, ParseError),
    ({"BestFare": "162600.5"}, NonIntegerAmountError),
    ({"Currency": "JPY"}, ParseError),
    ({"DecimalPlaces": "2"}, ParseError),
    ({"FlightDate": "2026-12-27"}, ParseError),
    ({"FlightDate": "26-DEC-2026"}, ParseError),
])
def test_unknown_values_stop(adapter, change, error):
    with pytest.raises(error):
        adapter.parse(_edited(lambda rs: rs["departureBestFareInfo"][0].update(change)))


@pytest.mark.parametrize("edit", [
    lambda rs: rs.pop("arrivalBestFareInfo"),
    lambda rs: rs.update(arrivalBestFareInfo=[]),
    lambda rs: rs["departureBestFareInfo"].pop(5),
])
def test_missing_days_or_directions_stop(adapter, edit):
    with pytest.raises(ParseError):
        adapter.parse(_edited(edit))


def test_request_must_match_the_wire(adapter):
    with pytest.raises(ParseError, match="req != wire"):
        adapter.parse(_capture(Destination="NRT"))
    with pytest.raises(ParseError, match="req != wire"):
        adapter.parse(replace(_capture(), req_date_to="2027-02-24"))


class _Page:
    """브라우저 대신 저장한 응답을 순서대로 돌려준다."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def evaluate(self, _js, request):
        import base64
        self.calls.append(request)
        status, body = self.replies.pop(0)
        return {"status": status, "type": "application/json",
                "body": base64.b64encode(body).decode()}


def _live(monkeypatch, *replies):
    adapter = AeroKAdapter(profile_dir=None, request_pause_s=0)
    page = _Page([(200, b'{"value":{"token":"t"}}'),
                  (200, (RAW / "aerok_routes_20261227.json").read_bytes()), *replies])
    monkeypatch.setattr(adapter, "_ensure_page", lambda: page)
    return adapter, page


def test_fetch_asks_each_window_with_one_token(monkeypatch):
    kix = (RAW / "aerok_cjjkix_rt_20270126.json").read_bytes()
    adapter, page = _live(monkeypatch, (400, NOT_FOUND), (200, kix), (400, NOT_FOUND))
    captures = adapter.fetch("CJJ", "KIX", "RT", "KOR")
    assert [c.http_status for c in captures] == [400, 200, 400]
    assert [c["token"] for c in page.calls] == [None, "t", "t", "t", "t"]
    assert not any("#" in c.request_url for c in captures)
    assert len(captures) == aerok_adapter.WINDOWS


def test_fetch_marks_a_route_that_is_empty_everywhere(monkeypatch):
    adapter, _ = _live(monkeypatch, *[(400, NOT_FOUND)] * 3)
    for capture in adapter.fetch("CJJ", "IBR", "RT", "KOR"):
        with pytest.raises(ParseError):
            adapter.parse(capture)


def test_fetch_stops_asking_after_a_block(monkeypatch):
    adapter, page = _live(monkeypatch, (403, b"blocked"))
    captures = adapter.fetch("CJJ", "KIX", "RT", "KOR")
    assert len(captures) == 1 and not page.replies
    with pytest.raises(BotChallengeError):
        adapter.parse(captures[0])


def test_unsupported_route_is_rejected_before_asking(monkeypatch):
    adapter, _ = _live(monkeypatch)
    with pytest.raises(UnsupportedRequest):
        adapter.fetch("ICN", "KIX", "RT", "KOR")
