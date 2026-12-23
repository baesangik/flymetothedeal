"""피치항공 예약 화면에서 2026-12-24에 직접 저장한 응답으로 검증한다.

검색/노선 fixture는 화면 데이터에서 쓰는 필드만 남긴 것이다. 원본에는 접속
IP와 세션 식별자가 함께 들어 있어서 저장소에 넣지 않는다.
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from ftd import peach_adapter
from ftd.adapter import (
    CarrierAdapter,
    NoFareError,
    NonIntegerAmountError,
    ParseError,
    RawCapture,
    Route,
)
from ftd.peach_adapter import (
    FARE_URL,
    LegSample,
    PeachAdapter,
    check_tax,
    month_windows,
    offered_from_session,
    read_samples,
)

RAW = Path(__file__).parent / "fixtures" / "raw"
SEARCH = json.loads((RAW / "peach_search_icnkix_20261224.json").read_text())
ROUTES = json.loads((RAW / "peach_routes_20261224.json").read_text())
OUT_DAY, IN_DAY = date(2027, 2, 7), date(2027, 2, 10)


def _samples(session=SEARCH):
    return read_samples(session, "ICN", "KIX", OUT_DAY, IN_DAY)


def _capture(o="ICN", d="KIX", body: bytes | None = None, **sample) -> RawCapture:
    leg = replace(_samples()[0 if o == "ICN" else 1], **sample)
    return RawCapture(
        carrier="MM", endpoint="calendar_rt", captured_at="2026-12-23T22:35:20Z",
        request_url=(
            f"{FARE_URL}?departure_airport={o}&arrival_airport={d}"
            f"&start_date=2027-02-01&end_date=2027-02-21#{leg.fragment()}"
        ),
        req_origin=o, req_destination=d, req_trip_type="RT", req_pos="KOR",
        req_currency=leg.currency, req_date_from="2027-02-01", req_date_to="2027-02-21",
        parser_version=PeachAdapter.parser_version, http_status=200,
        content_type="application/json; charset=utf-8",
        body=body or (RAW / f"peach_{(o + d).lower()}_rt_20270201.json").read_bytes(),
    )


def _edited(edit) -> bytes:
    values = json.loads(_capture().body)
    edit(values)
    return json.dumps(values).encode()


@pytest.fixture
def adapter():
    return PeachAdapter(profile_dir=None)


def test_adapter_satisfies_protocol(adapter):
    assert isinstance(adapter, CarrierAdapter)


def test_routes_come_from_first_screen():
    routes, airports = offered_from_session(ROUTES)
    assert {(r.origin, r.destination) for r in routes} == {
        ("ICN", "KIX"), ("ICN", "NRT"), ("ICN", "HND"), ("GMP", "KIX"), ("GMP", "NGO"),
    }
    assert airports["ICN"]["country"] == "KR"
    assert airports["KIX"]["country"] == "JP"
    assert set(airports) == {"ICN", "GMP", "KIX", "NRT", "HND", "NGO"}


def test_search_sample_measures_currency_tax_and_fee():
    assert _samples() == (
        LegSample("KRW", 24000, 7000, "2027-02-07", 171800),
        LegSample("KRW", 39600, 7000, "2027-02-10", 219800),
    )


def test_calendar_amount_adds_tax_and_fee_and_keeps_parts(adapter):
    out, back = adapter.parse(_capture()), adapter.parse(_capture("KIX", "ICN"))
    assert {r.trip_type for r in out} == {"RT_OUT"}
    assert {r.trip_type for r in back} == {"RT_IN"}
    assert len(out) == len(back) == 21
    row = next(r for r in out if r.travel_date == "2027-02-07")
    assert (row.amount, row.currency, row.price_kind) == (202800, "KRW", "calendar")
    assert row.extras["fareAmount"] == 171800
    assert row.extras["taxAmount"] == 24000
    assert row.extras["ticketingFee"] == 7000
    row = next(r for r in back if r.travel_date == "2027-02-10")
    assert row.amount == 219800 + 39600 + 7000


@pytest.mark.parametrize("sample", [
    {"fare": 171800 // 9},      # 표본은 엔화인데 달력은 원화
    {"fare": 171800 * 9},       # 그 반대
])
def test_currency_scale_mismatch_stops(adapter, sample):
    with pytest.raises(ParseError, match="통화가 바뀌었을"):
        adapter.parse(_capture(**sample))


def test_measured_currency_must_match_request_axis(adapter):
    with pytest.raises(ParseError, match="표본 통화"):
        adapter.parse(replace(_capture(), req_currency="JPY"))


def test_yen_session_stops_instead_of_using_won_table():
    session = copy.deepcopy(SEARCH)
    session["mainCurrencyCode"] = "JPY"
    with pytest.raises(ParseError, match="JPY 기준이 없다"):
        _samples(session)


@pytest.mark.parametrize("leg", [0, 1])
def test_tax_different_from_table_stops(leg):
    session = copy.deepcopy(SEARCH)
    for flight in session["flightSearchResults"][leg]:
        flight["taxAdultDetails"][0]["amount"] = "9900.0"
    with pytest.raises(ParseError, match="고정"):
        _samples(session)


def test_new_tax_item_and_unknown_airport_stop():
    details = SEARCH["flightSearchResults"][1][0]["taxAdultDetails"]
    with pytest.raises(ParseError, match="세금 항목이"):
        check_tax("KIX", "KRW", [*details, {"name": "NEW TAX", "amount": "100.0"}])
    with pytest.raises(ParseError, match="고정표에 없다"):
        check_tax("FUK", "KRW", details)


@pytest.mark.parametrize("rate", ["8.10", "8.64", "9.35", "10.02"])
def test_tax_check_follows_exchange_rate(rate):
    """환율만 움직였으면 멈추지 않는다."""
    from decimal import ROUND_CEILING, Decimal

    details = [
        {"name": name,
         "amount": str((yen * Decimal(rate) / 100).to_integral_value(ROUND_CEILING) * 100)}
        for name, yen in peach_adapter.JPY_TAXES["KIX"].items()
    ]
    assert check_tax("KIX", "KRW", details) == sum(int(x["amount"]) for x in details)


def test_ticketing_fee_change_stops():
    session = copy.deepcopy(SEARCH)
    flights = [f for f in session["flightSearchResults"][0] if f["fares"].get("minimum")]
    flights[0]["fares"]["minimum"]["ticketingFee"] = 8000
    with pytest.raises(ParseError, match="발권 수수료"):
        _samples(session)


def test_sample_without_flights_is_not_a_measurement():
    session = copy.deepcopy(SEARCH)
    session["flightSearchResults"][1] = []
    assert _samples(session) is None


def test_sample_wire_mismatch_stops():
    with pytest.raises(ParseError, match="req != wire"):
        read_samples(SEARCH, "GMP", "KIX", OUT_DAY, IN_DAY)


def test_full_day_is_null_and_full_month_is_no_fare(adapter):
    def close(values, count):
        for value in values[:count]:
            value.update(isFullSeat=True, price=None, remains=None)

    rows = adapter.parse(_capture(body=_edited(lambda v: close(v, 1))))
    assert rows[0].amount is None and rows[1].amount
    with pytest.raises(NoFareError):
        adapter.parse(_capture(body=_edited(lambda v: close(v, len(v)))))


def test_broken_calendars_stop(adapter):
    with pytest.raises(ParseError, match="날짜가 요청"):
        adapter.parse(_capture(body=_edited(lambda v: v.pop())))
    with pytest.raises(ParseError, match="isFullSeat"):
        adapter.parse(_capture(body=_edited(lambda v: v[0].update(price=None))))
    with pytest.raises(NonIntegerAmountError):
        adapter.parse(_capture(body=_edited(lambda v: v[0].update(price="121800.5"))))
    with pytest.raises(ParseError, match="0이다"):
        adapter.parse(_capture(body=_edited(lambda v: v[0].update(price="0.0"))))
    with pytest.raises(ParseError, match="배열이 아니다"):
        adapter.parse(_capture(body=b'{"message": "x"}'))


def test_error_page_with_http_200_stops(adapter):
    body = "<!DOCTYPE html><title>진행이 중단되었습니다</title>".encode()
    with pytest.raises(ParseError, match="오류 화면"):
        adapter.parse(_capture(body=body))


def test_request_url_route_must_match_request_axis(adapter):
    with pytest.raises(ParseError, match="req != wire"):
        adapter.parse(replace(_capture(), req_origin="GMP"))


def test_windows_stay_inside_one_month_and_cover_every_day():
    windows = month_windows(date(2026, 12, 24), 180)
    assert windows[0] == (date(2026, 12, 24), date(2026, 12, 31))
    assert sum((end - start).days + 1 for start, end in windows) == 180
    assert all((s.year, s.month) == (e.year, e.month) for s, e in windows)


def test_fetch_requests_sample_month_first_and_stops_on_broken_session(monkeypatch):
    adapter = PeachAdapter(profile_dir=None, request_pause_s=0)
    adapter._routes = [Route("MM", "ICN", "KIX")]
    monkeypatch.setattr(adapter, "_ensure_page", lambda: None)
    today = peach_adapter.datetime.now(peach_adapter.ZoneInfo("Asia/Seoul")).date()
    sample_day = (today + peach_adapter.timedelta(days=45)).isoformat()
    sample = LegSample("KRW", 24000, 7000, sample_day, 100000)
    monkeypatch.setattr(adapter, "_measure", lambda *a: (sample, sample))
    asked = []

    def respond(page, o, d, leg, start, end, content_type="application/json"):
        asked.append((o, start.isoformat(), end.isoformat()))
        return replace(_capture(), content_type=content_type)

    monkeypatch.setattr(adapter, "_request_capture", respond)
    captures = adapter.fetch("ICN", "KIX", "RT", "KOR")
    assert len(captures) == 2 * len(month_windows(today))
    assert [o for o, start, end in asked[:2] if start <= sample_day <= end] == ["ICN", "KIX"]

    monkeypatch.setattr(
        adapter, "_request_capture", lambda *a: respond(*a, content_type="text/html")
    )
    assert len(adapter.fetch("ICN", "KIX", "RT", "KOR")) == 1


class _Page:
    """검색 화면 데이터가 늦게 실리거나 끝내 없는 페이지."""

    def __init__(self, session):
        self.session = session
        self.gotos = 0

    def goto(self, url, **kwargs):
        self.gotos += 1
        return type("Response", (), {"status": 200})()

    def wait_for_function(self, script, timeout):
        self.waited = True
        if self.session is None:
            raise peach_adapter.PlaywrightTimeoutError("timeout")

    def evaluate(self, script):
        return self.session if getattr(self, "waited", False) else None

    def title(self):
        return ""

    def content(self):
        return "<html><body>빈 화면</body></html>"


def test_search_waits_for_late_data_without_asking_again(adapter):
    page = _Page(SEARCH)
    assert adapter._search(page, "ICN", "KIX", OUT_DAY, IN_DAY) is SEARCH
    assert page.gotos == 1


def test_search_without_data_stops_and_reports_the_page(adapter):
    page = _Page(None)
    with pytest.raises(peach_adapter.AdapterError, match="빈 화면"):
        adapter._search(page, "ICN", "KIX", OUT_DAY, IN_DAY)
    assert page.gotos == 1
