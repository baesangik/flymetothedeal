"""에어부산 예약 화면에서 저장한 실제 응답으로 검증한다.

공개 저장소라 응답의 ``param.uipAddr``(요청한 쪽 IP)만 비웠다.
"""

import json
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

import pytest

from ftd import db, runner
from ftd.adapter import (
    BotChallengeError,
    NoFareError,
    ParseError,
    RawCapture,
    Route,
    UnsupportedRequest,
)
from ftd.airbusan_adapter import (
    FARE_URL,
    AirBusanAdapter,
    Surcharge,
    _legs,
    offered_from_cities,
    request_body,
    split_surcharge,
    travel_days,
)

RAW = Path(__file__).parent / "fixtures" / "raw"
CITIES = json.loads((RAW / "airbusan_cities_20261226.json").read_text())
TODAY = date(2026, 12, 26)
#: 2026-12-26 편도 PUS->FUK(19,000/54,000)와 왕복 합계(64,700/108,000)에서 잰 값.
PUSFUK = Surcharge(19000, 54000, 45700, 54000)


def _capture(name="pusfuk_rt_20270213", o="PUS", d="FUK", day="2027-02-13",
             surcharge=PUSFUK, body=None, **overrides) -> RawCapture:
    fragment = f"#{urlencode(vars(surcharge))}" if surcharge else ""
    fields = dict(
        carrier="BX", endpoint="avail_rt", captured_at="2026-12-26T00:00:00Z",
        request_url=FARE_URL + fragment, request_method="POST",
        request_body=request_body(o, d, date.fromisoformat(day)),
        req_origin=o, req_destination=d, req_trip_type="RT", req_pos="KOR",
        req_currency="KRW", req_date_from=day, req_date_to=day,
        parser_version=AirBusanAdapter.parser_version, http_status=200,
        body=body or (RAW / f"airbusan_{name}.json").read_bytes(),
    )
    return RawCapture(**{**fields, **overrides})


def _parse(cap):
    return AirBusanAdapter(profile_dir=None).parse(cap)


def _edited(edit) -> bytes:
    payload = json.loads(_capture().body)
    edit(payload)
    return json.dumps(payload).encode()


def test_day_gives_cheapest_total_for_both_directions():
    out, back = _parse(_capture())
    assert (out.origin, out.destination, out.trip_type) == ("PUS", "FUK", "RT_OUT")
    assert (back.origin, back.destination, back.trip_type) == ("FUK", "PUS", "RT_IN")
    assert out.travel_date == back.travel_date == "2027-02-13"
    assert out.amount == 95000 + 19000 + 54000
    assert back.amount == 90000 + 45700 + 54000
    assert (out.extras["flightNo"], out.extras["subCls"]) == ("BX0515", "LC")
    assert {out.price_kind, back.price_kind} == {"calendar"}


def test_sold_out_return_keeps_outbound_with_measured_surcharge():
    # 오는 편이 매진이면 pubTaxFuel이 0으로 온다. 표본 값을 쓴다.
    out, back = _parse(_capture("pusfuk_rt_20261227_noreturn", day="2026-12-27"))
    assert out.amount == 120000 + 19000 + 54000
    assert back.amount is None
    assert back.extras == {"flights": 4}


def test_day_without_flights_is_unpriced_and_needs_no_surcharge():
    rows = _parse(_capture("pustak_rt_20270210_noflight", d="TAK",
                           day="2027-02-10", surcharge=None))
    assert [(r.amount, r.extras) for r in rows] == [(None, {"flights": 0})] * 2


def test_empty_result_is_no_fare_not_no_service():
    with pytest.raises(NoFareError):
        _parse(_capture("puskmi_rt_20270303_empty", d="KMI", day="2027-03-03",
                        surcharge=None))


def test_blank_reply_without_request_axes_is_not_no_fare():
    # 2026-12-26 200번째 요청 뒤부터 온 실제 응답. 결과 없음(NoFareError)과 섞지 않는다.
    with pytest.raises(ParseError, match="빈 응답"):
        _parse(_capture("pusfuk_rt_20270219_blank", day="2027-02-19"))


def test_fetch_keeps_blank_reply_and_stops_asking(monkeypatch):
    days = [date(2027, 2, 19), date(2027, 2, 20), date(2027, 2, 21)]
    monkeypatch.setattr("ftd.airbusan_adapter.travel_days", lambda *args: days)
    blank = (RAW / "airbusan_pusfuk_rt_20270219_blank.json").read_bytes()
    calls = []

    class Blank(AirBusanAdapter):
        def _ensure_page(self):
            return None

        def _call(self, page, url, body=None):
            if body is None:
                return {"status": 200, "type": "text/plain",
                        "body": (RAW / "airbusan_cities_20261226.json").read_bytes()}
            calls.append(body)
            return {"status": 200, "type": "text/plain", "body": blank}

    captures = Blank(profile_dir=None, request_pause_s=0).fetch("PUS", "FUK", "RT", "KOR")
    assert len(calls) == 1
    assert [cap.body for cap in captures] == [blank]


def test_one_way_sample_splits_round_trip_surcharge():
    day = "2027-02-10"
    _, total = _legs((RAW / "airbusan_icnnrt_rt_20270210.json").read_bytes(),
                     [("ICN", "NRT", day), ("NRT", "ICN", day)])
    _, single = _legs((RAW / "airbusan_icnnrt_ow_20270210.json").read_bytes(),
                      [("ICN", "NRT", day)])
    surcharge = split_surcharge(total, single)
    assert surcharge == Surcharge(24000, 95900, 40800, 95800)
    rows = _parse(_capture("icnnrt_rt_20270210", "ICN", "NRT", day, surcharge))
    assert [r.amount for r in rows] == [30000 + 119900, 200000 + 136600]
    with pytest.raises(ParseError):
        split_surcharge(single, single)


@pytest.mark.parametrize("cap", [
    _capture(surcharge=None),
    _capture(surcharge=Surcharge(19000, 54000, 45700, 54001)),
    _capture(day="2027-02-14"),
    _capture(d="KIX"),
    _capture(request_body="tripType=OW"),
    _capture(http_status=500),
    _capture(body=b"<html></html>"),
    _capture(body=_edited(lambda p: p.pop("listItineraryFare"))),
    _capture(body=_edited(lambda p: p.update(errorCode="EE599"))),
    _capture(body=_edited(
        lambda p: p["listItineraryFare"][0]["listFlight"][0]["listCls"][0].update(
            currency="JPY"))),
    _capture(body=_edited(
        lambda p: p["listItineraryFare"][0]["listFlight"][0]["listCls"][0].update(
            priceAd=0))),
])
def test_contract_changes_fail_closed(cap):
    with pytest.raises(ParseError):
        _parse(cap)


def test_challenge_stops():
    with pytest.raises(BotChallengeError):
        _parse(_capture(http_status=403))


def test_group_only_fares_are_skipped_for_one_adult():
    def group_only(payload):
        for flight in payload["listItineraryFare"][0]["listFlight"]:
            for cls in flight["listCls"]:
                if cls["subCls"] == "LC":
                    cls.update(mplusnM=1, mplusnN=1)
    assert _parse(_capture(body=_edited(group_only)))[0].extras["fareAmount"] == 100000


def test_routes_and_airports_come_from_city_response():
    routes, airports = offered_from_cities(CITIES)
    texts = {f"{r.origin}-{r.destination}" for r in routes}
    assert len(routes) == 16
    assert {"PUS-FUK", "PUS-FSZ", "ICN-NRT"} <= texts
    assert airports["FUK"] == {"iata": "FUK", "name": "후쿠오카", "country": "JP"}
    assert set(airports) == {c for r in routes for c in (r.origin, r.destination)}


def test_travel_days_follow_the_screen_calendar():
    # 비트맵이 없는 노선은 마지막 운항일까지 매일, 있는 노선은 열린 날만.
    every = travel_days(CITIES, "PUS", "FUK", TODAY)
    assert (every[0], every[-1], len(every)) == (TODAY, date(2027, 3, 27), 92)
    takamatsu = travel_days(CITIES, "PUS", "TAK", TODAY)
    assert len(takamatsu) == 40
    assert date(2027, 2, 10) not in takamatsu   # 실제 조회에서도 편이 없던 날
    assert travel_days(CITIES, "PUS", "IBR", TODAY) == []   # 2026년 비트맵만 남은 노선
    assert len(travel_days(CITIES, "PUS", "KMI", TODAY)) == 12   # 12/26~31과 2027년 6일
    assert travel_days(CITIES, "ICN", "NRT", TODAY)[0] == TODAY   # 2027년 비트맵만 있다


@pytest.mark.parametrize("trip_type,pos", [("OW", "KOR"), ("RT", "JPN")])
def test_out_of_scope_requests_stop_before_browser(trip_type, pos, tmp_path):
    with pytest.raises(UnsupportedRequest):
        AirBusanAdapter(profile_dir=tmp_path / "unused").fetch("PUS", "FUK", trip_type, pos)


class _Saved(AirBusanAdapter):
    """네트워크만 저장된 응답으로 바꾼다."""

    def _ensure_page(self):
        return None

    def _call(self, page, url, body=None):
        if body is None:
            name = "cities_20261226"
        else:
            name = "icnnrt_ow_20270210" if "tripType=OW" in body else "icnnrt_rt_20270210"
        return {"status": 200, "type": "text/plain; charset=utf-8",
                "body": (RAW / f"airbusan_{name}.json").read_bytes()}


def test_runner_measures_surcharge_once_and_stores_both_directions(conn, monkeypatch):
    monkeypatch.setattr("ftd.airbusan_adapter.travel_days",
                        lambda *args: [date(2027, 2, 10)])
    summary = runner.collect(
        conn, _Saved(profile_dir=None, request_pause_s=0),
        routes=[Route("BX", "ICN", "NRT")], trip_type="RT", spacing=0,
    )
    assert (summary["ok"], summary["captures"], summary["rows"]) == (1, 1, 2)
    amounts = conn.execute(
        "SELECT trip_type, amount FROM price_obs ORDER BY trip_type DESC").fetchall()
    assert [tuple(row) for row in amounts] == [("RT_OUT", 149900), ("RT_IN", 336600)]


def test_surcharge_can_be_measured_across_different_days():
    """당일 왕복이 없을 때 쓰는 표본: 가는 날 2/10, 오는 날 2/20 실제 조회."""
    class Saved(AirBusanAdapter):
        def _call(self, page, url, body=None):
            name = "ow_20270210" if "tripType=OW" in body else "rt_20270210_20270220"
            return {"status": 200, "type": "text/plain",
                    "body": (RAW / f"airbusan_pusfuk_{name}.json").read_bytes()}

    adapter = Saved(profile_dir=None, request_pause_s=0)
    assert adapter._measure(None, "PUS", "FUK", date(2027, 2, 10),
                            date(2027, 2, 20)) == PUSFUK


class _Days(AirBusanAdapter):
    """여행일마다 저장된 실제 응답을 주고 요청 횟수를 센다."""

    names = {
        ("FUK", "2027-02-13"): "pusfuk_rt_20270213",
        ("FUK", "2026-12-27"): "pusfuk_rt_20261227_noreturn",
        ("FUK", "2027-02-19"): "pusfuk_rt_20270219_blank",
        ("KMI", "2027-03-03"): "puskmi_rt_20270303_empty",
    }

    def __init__(self):
        super().__init__(profile_dir=None, request_pause_s=0)
        self.asked = []

    def _ensure_page(self):
        return None

    def _call(self, page, url, body=None):
        if body is None:   # 노선 조사는 세지 않는다
            return {"status": 200, "type": "text/plain",
                    "body": (RAW / "airbusan_cities_20261226.json").read_bytes()}
        self._calls += 1
        query = dict(parse_qsl(body))
        self.asked.append((query["arrCity1"], query["depDate1"]))
        return {"status": 200, "type": "text/plain",
                "body": (RAW / f"airbusan_{self.names[self.asked[-1]]}.json").read_bytes()}

    def _measure(self, *args):
        self._calls += 1
        return PUSFUK


def _collect_days(conn, monkeypatch, days, since=None, calls=3):
    monkeypatch.setattr("ftd.airbusan_adapter.SESSION_CALLS", calls)
    monkeypatch.setattr(
        "ftd.airbusan_adapter.travel_days",
        lambda cities, o, d, *args: [date.fromisoformat(day) for day in days[d]])
    adapter = _Days()
    summary = runner.collect(conn, adapter, routes=[Route("BX", "PUS", d) for d in days],
                             trip_type="RT", spacing=0, skip_observed_since=since)
    return adapter, summary


def test_next_run_asks_only_days_not_seen_since(conn, monkeypatch):
    days = {"FUK": ["2027-02-13", "2026-12-27", "2027-02-19"]}
    since = "2000-01-01T00:00:00Z"
    first, summary = _collect_days(conn, monkeypatch, days, since)
    assert first.asked == [("FUK", "2027-02-13"), ("FUK", "2026-12-27")]
    assert (summary["failed"], summary["rows"]) == (0, 4)

    # 이어받은 실행은 남은 날만 묻고, 앞 실행이 잰 표본을 다시 쓴다.
    second, summary = _collect_days(conn, monkeypatch, days, since)
    assert second.asked == [("FUK", "2027-02-19")]
    assert second._measured == {("PUS", "FUK"): PUSFUK}
    # 빈 응답은 본 것으로 치지 않는다.
    assert summary["failed"] == 1
    third, _ = _collect_days(conn, monkeypatch, days, since)
    assert third.asked == [("FUK", "2027-02-19")]
    # 보강이 아니면 처음부터 다시 묻고 표본도 새로 잰다.
    full, _ = _collect_days(conn, monkeypatch, days)
    assert full.asked[0] == ("FUK", "2027-02-13")
    assert full._measured == {}


def test_no_fare_days_are_remembered_and_finished_routes_skipped(conn, monkeypatch):
    db.upsert_airports(conn, [{"iata": "KMI"}])
    days = {"KMI": ["2027-03-03"]}
    since = "2000-01-01T00:00:00Z"
    _collect_days(conn, monkeypatch, days, since)
    again, summary = _collect_days(conn, monkeypatch, days, since)
    assert again.asked == []
    assert (summary["routes"], summary["skipped_done"]) == (0, 1)


def test_blank_reply_defers_the_other_routes_and_they_go_first_next(conn, monkeypatch):
    db.upsert_airports(conn, [{"iata": "KMI"}])
    days = {"FUK": ["2027-02-13", "2027-02-19"], "KMI": ["2027-03-03"]}
    first, summary = _collect_days(conn, monkeypatch, days, calls=9)
    assert first.asked == [("FUK", "2027-02-13"), ("FUK", "2027-02-19")]
    assert (summary["failed"], summary["deferred"]) == (1, 1)
    second, _ = _collect_days(conn, monkeypatch, days, calls=9)
    assert second.asked[0] == ("KMI", "2027-03-03")


def test_running_out_before_the_surcharge_sample_is_deferred_not_failed(conn, monkeypatch):
    days = {"FUK": ["2026-12-27", "2027-02-13"]}
    adapter, summary = _collect_days(conn, monkeypatch, days)
    assert adapter.asked == [("FUK", "2026-12-27")]
    assert (summary["failed"], summary["deferred"], summary["captures"]) == (0, 1, 0)
