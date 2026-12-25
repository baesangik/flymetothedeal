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
    BotChallengeError,
    BrowserGoneError,
    CarrierAdapter,
    NoFareError,
    NoServiceError,
    NonIntegerAmountError,
    ParseError,
    RawCapture,
    Route,
)
from ftd.jejuair_adapter import (
    ROUTES_PER_PAGE,
    JejuAirAdapter,
    UnsupportedRequest,
    _calendar_search_months,
    _window_for,
)

RAW = Path(__file__).parent / "fixtures" / "raw"
CALENDAR = RAW / "jejuair_icnkix_rt_20260909.json"
#: 2026-09-13 실패 raw. 과거 날짜 cutoff가 GMP->CTS는 09-10,
#: CTS->GMP는 09-11로 방향마다 하루 달랐다.
CALENDAR_GMP_CTS = RAW / "jejuair_gmpcts_rt_20260913.json"
#: searchStartDate=2027-03-01 응답. 창 앞에 2027-02-28이 하나 붙어 온 실측 사례다.
CALENDAR_MAR = RAW / "jejuair_icnkix_rt_20270301.json"
#: 위 응답을 만든 실제 POST 본문(화면이 보낸 그대로).
CALENDAR_MAR_REQUEST = (
    "lowestFareCalendar=%7B%22tripRoute%22%3A%5B%7B%22searchStartDate%22%3A%222027-03-01%22%2C%22originAirport%22%3A%22ICN%22%2C%22destinationAirport%22%3A%22KIX%22%7D%2C%7B%22searchStartDate%22%3A%222027-03-01%22%2C%22originAirport%22%3A%22KIX%22%2C%22destinationAirport%22%3A%22ICN%22%7D%5D%2C%22passengers%22%3A%5B%7B%22type%22%3A%22ADT%22%2C%22count%22%3A%221%22%7D%5D%7D&pageId=0000000127"
)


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
        req_date_from="2026-09-01",
        req_date_to="2026-10-31",
        parser_version=JejuAirAdapter.parser_version,
        http_status=200,
        content_type="application/json",
        body=CALENDAR.read_bytes(),
    )


def test_satisfies_carrier_adapter_protocol_without_starting_browser(tmp_path):
    adapter = JejuAirAdapter(profile_dir=tmp_path / "profile")
    assert isinstance(adapter, CarrierAdapter)


def test_180_days_requests_one_month_at_a_time():
    # 응답은 다음 달까지 덮어도, UI는 다음 달 버튼을 한 번씩 눌러
    # 한 달 간격으로 요청한다.
    assert _calendar_search_months(date(2026, 9, 9), 180) == [
        date(2026, 9, 1),
        date(2026, 10, 1),
        date(2026, 11, 1),
        date(2026, 12, 1),
        date(2027, 1, 1),
        date(2027, 2, 1),
    ]
    assert _window_for(date(2026, 9, 1)) == (date(2026, 9, 1), date(2026, 10, 31))


def test_waits_for_site_calendar_loading_to_finish():
    class Loading:
        def __init__(self):
            self.waited = None

        def wait_for(self, **kwargs):
            self.waited = kwargs

    class Page:
        def __init__(self):
            self.loading = Loading()
            self.selector = None

        def locator(self, selector):
            self.selector = selector
            return self.loading

    page = Page()
    adapter = JejuAirAdapter(profile_dir=None, timeout_ms=12_345)

    adapter._wait_calendar_loaded(page)

    assert page.selector == ".lowfare-loading-overlay"
    assert page.loading.waited == {"state": "hidden", "timeout": 12_345}


class _ReloadingAdapter(JejuAirAdapter):
    """페이지와 세션만 대신한다. 다시 연 횟수를 센다."""

    def __init__(self, challenge=False):
        super().__init__(profile_dir=None)
        self.reloads = 0
        self.challenge = challenge
        self._session = self

    def _ensure_page(self):
        return self

    def reload(self, **kwargs):
        self.reloads += 1

    def _ready_locator(self, page):
        return self

    def wait_for(self, **kwargs):
        pass

    def assert_no_challenge(self, label, **kwargs):
        if self.challenge:
            raise BotChallengeError(label)

    def _dismiss_overlays(self, page):
        return []


def test_page_is_reopened_every_few_routes():
    adapter = _ReloadingAdapter()
    counts = []
    for _ in range(ROUTES_PER_PAGE * 2 + 1):
        adapter._fresh_page()
        counts.append(adapter.reloads)
    assert counts == [0] * ROUTES_PER_PAGE + [1] * ROUTES_PER_PAGE + [2]


def test_challenge_after_reopening_stops_the_carrier():
    adapter = _ReloadingAdapter(challenge=True)
    for _ in range(ROUTES_PER_PAGE):
        adapter._fresh_page()
    with pytest.raises(BrowserGoneError, match="BotChallengeError"):
        adapter._fresh_page()


def test_response_capture_keeps_actual_post_body_without_duplicate_field():
    class Request:
        post_data = "lowestFareCalendar=actual-wire-body"

    class Response:
        request = Request()
        status = 200
        headers = {"content-type": "application/json"}

        @staticmethod
        def body():
            return b'{}'

    adapter = JejuAirAdapter(profile_dir=None)

    cap = adapter._response_capture(
        Response(), "ICN", "KIX", date(2026, 9, 1), date(2026, 10, 31)
    )

    assert cap.request_body == "lowestFareCalendar=actual-wire-body"
    assert cap.body == b'{}'


def test_empty_success_response_is_explicit_no_result():
    class Response:
        status = 200

        @staticmethod
        def json():
            return {"code": "0000", "message": "SUCCESS", "data": {}}

    assert JejuAirAdapter._calendar_response_state(Response()) == "empty"

    cap = replace(
        _capture(),
        body=json.dumps({"code": "0000", "message": "SUCCESS", "data": {}}).encode(),
    )
    with pytest.raises(NoServiceError, match="조회 결과 없음"):
        JejuAirAdapter(profile_dir=None).parse(cap)


def test_days_before_the_window_belong_to_the_previous_capture():
    """서버가 창 앞에 붙여 주는 날짜는 버린다(앞 capture가 이미 덮었다)."""
    cap = replace(
        _capture(),
        req_origin="ICN",
        req_destination="KIX",
        req_date_from="2027-03-01",
        req_date_to="2027-04-30",
        request_body=CALENDAR_MAR_REQUEST,
        body=CALENDAR_MAR.read_bytes(),
    )
    rows = JejuAirAdapter(profile_dir=None).parse(cap)

    assert min(r.travel_date for r in rows) == "2027-03-01"
    assert max(r.travel_date for r in rows) == "2027-04-30"
    assert len(rows) == 61 * 2
    assert "2027-02-28" not in {r.travel_date for r in rows}


def test_real_response_allows_direction_specific_past_cutoff():
    """방향별 시작일은 달라도 각각 창 끝까지 연속이면 완전한 응답이다."""
    request = {
        "tripRoute": [
            {
                "searchStartDate": "2026-09-01",
                "originAirport": "GMP",
                "destinationAirport": "CTS",
            },
            {
                "searchStartDate": "2026-09-01",
                "originAirport": "CTS",
                "destinationAirport": "GMP",
            },
        ],
        "passengers": [{"type": "ADT", "count": "1"}],
    }
    cap = replace(
        _capture(),
        captured_at="2026-09-12T17:44:30Z",
        request_body=urlencode(
            {
                "lowestFareCalendar": json.dumps(
                    request, ensure_ascii=False, separators=(",", ":")
                ),
                "pageId": "0000000127",
            }
        ),
        req_origin="GMP",
        req_destination="CTS",
        body=CALENDAR_GMP_CTS.read_bytes(),
    )

    rows = JejuAirAdapter(profile_dir=None).parse(cap)

    by_direction = {
        (origin, destination): sorted(
            row.travel_date
            for row in rows
            if (row.origin, row.destination) == (origin, destination)
        )
        for origin, destination in (("GMP", "CTS"), ("CTS", "GMP"))
    }
    assert len(rows) == 103
    assert by_direction[("GMP", "CTS")][0] == "2026-09-10"
    assert by_direction[("CTS", "GMP")][0] == "2026-09-11"
    assert {dates[-1] for dates in by_direction.values()} == {"2026-10-31"}


def test_dates_past_the_window_fail_closed():
    payload = json.loads(CALENDAR_MAR.read_bytes())
    for item in payload["data"]["lowfares"]["lowFareDateMarkets"]:
        if item["departureDate"].startswith("2027-04-30"):
            item["departureDate"] = "2027-05-01T00:00:00"
            item["cvtDepartureDate"] = "20270501"
    cap = replace(
        _capture(),
        req_date_from="2027-03-01",
        req_date_to="2027-04-30",
        request_body=CALENDAR_MAR_REQUEST,
        body=json.dumps(payload).encode(),
    )
    with pytest.raises(ParseError, match="뒤로 넘친다"):
        JejuAirAdapter(profile_dir=None).parse(cap)


def test_capture_window_must_come_from_the_real_request():
    # fetch 루프가 상상한 창이 raw에 박히면 재파싱으로도 못 고친다.
    cap = replace(_capture(), req_date_from="2026-12-01", req_date_to="2027-03-08")
    with pytest.raises(ParseError, match="capture 창이 실제 요청과 다르다"):
        JejuAirAdapter(profile_dir=None).parse(cap)


def test_parse_real_response_splits_both_directions_and_sums_total():
    rows = JejuAirAdapter(profile_dir=None).parse(_capture())

    assert len(rows) == 110
    assert {r.trip_type for r in rows} == {"RT_OUT", "RT_IN"}
    assert {(r.origin, r.destination, r.trip_type) for r in rows} == {
        ("ICN", "KIX", "RT_OUT"),
        ("KIX", "ICN", "RT_IN"),
    }
    assert min(r.travel_date for r in rows) == "2026-09-07"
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


def test_real_all_no_flights_shape_accepts_string_null_currency():
    # 2026-09-10~12 실제 ICN<->HKD capture 3건에서 반복 관측한 형태:
    # 모든 행이 noFlights=true일 때 currencyCode가 문자열 "null"이었다.
    payload = json.loads(CALENDAR.read_bytes())
    lowfares = payload["data"]["lowfares"]
    lowfares["currencyCode"] = "null"
    for item in lowfares["lowFareDateMarkets"]:
        item.pop("lowestFareAmount", None)
        item["noFlights"] = True
    cap = replace(_capture(), body=json.dumps(payload).encode())

    with pytest.raises(NoServiceError, match="모든 달력 행"):
        JejuAirAdapter(profile_dir=None).parse(cap)


def _nosale_capture(origin: str, destination: str, fixture: str) -> RawCapture:
    """2026-12-19 판매 전 창(searchStartDate=2027-04-01) 실제 응답."""
    request = {
        "tripRoute": [
            {"searchStartDate": "2027-04-01", "originAirport": origin,
             "destinationAirport": destination},
            {"searchStartDate": "2027-04-01", "originAirport": destination,
             "destinationAirport": origin},
        ],
        "passengers": [{"type": "ADT", "count": "1"}],
    }
    return replace(
        _capture(),
        captured_at="2026-12-19T17:13:52Z",
        request_body=urlencode({
            "lowestFareCalendar": json.dumps(request, separators=(",", ":")),
            "pageId": "0000000127",
        }),
        req_origin=origin,
        req_destination=destination,
        req_date_from="2027-04-01",
        req_date_to="2027-05-31",
        body=(RAW / fixture).read_bytes(),
    )


@pytest.mark.parametrize(
    ("origin", "destination", "fixture"),
    [
        # currencyCode="null", includeTaxesAndFees=false
        ("GMP", "CTS", "jejuair_gmpcts_rt_20270401_nosale.json"),
        # currencyCode 키 없음, includeTaxesAndFees=true, source=CACHE
        ("ICN", "FSZ", "jejuair_icnfsz_rt_20270401_nosale.json"),
    ],
)
def test_real_nosale_month_all_no_flights_is_no_service(origin, destination, fixture):
    cap = _nosale_capture(origin, destination, fixture)
    with pytest.raises(NoServiceError, match="모든 달력 행"):
        JejuAirAdapter(profile_dir=None).parse(cap)


def test_real_unsold_month_without_no_flights_is_no_fare():
    """2026-12-22 GMP<->FUK 2027-04 창 실제 응답: 통화 "null", 모든 행
    noFlights=false, 운임 0건. 운항 여부는 모르므로 미운항이 아니라 NoFareError다."""
    cap = replace(
        _nosale_capture("GMP", "FUK", "jejuair_gmpfuk_rt_20270401_nofare.json"),
        captured_at="2026-12-21T19:06:41Z",
    )
    with pytest.raises(NoFareError, match="운임 0건"):
        JejuAirAdapter(profile_dir=None).parse(cap)


def test_excluded_taxes_with_any_fare_still_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    payload["data"]["lowfares"]["includeTaxesAndFees"] = False
    cap = replace(_capture(), body=json.dumps(payload).encode())

    with pytest.raises(ParseError, match="세금/수수료 포함 총액"):
        JejuAirAdapter(profile_dir=None).parse(cap)


def test_string_null_currency_with_any_fare_still_fails_closed():
    payload = json.loads(CALENDAR.read_bytes())
    payload["data"]["lowfares"]["currencyCode"] = "null"
    cap = replace(_capture(), body=json.dumps(payload).encode())

    with pytest.raises(ParseError, match="currency='null'"):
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

    with pytest.raises(ParseError, match="연속이 아니다"):
        JejuAirAdapter(profile_dir=None).parse(cap)


@pytest.mark.parametrize("trip_type,pos", [("OW", "KOR"), ("RT", "JPN")])
def test_out_of_scope_requests_stop_before_browser(trip_type, pos, tmp_path):
    adapter = JejuAirAdapter(profile_dir=tmp_path / "unused")
    with pytest.raises(UnsupportedRequest):
        adapter.fetch("ICN", "KIX", trip_type, pos)


class _SavedRoundTrip(JejuAirAdapter):
    """네트워크 대신 위 실제 응답 하나를 넘기는 러너 배선용 어댑터."""

    def offered_routes(self):
        return self.routes()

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
    assert summary["rows"] == 110
    assert conn.execute("SELECT count(*) FROM raw_capture").fetchone()[0] == 1
    snapshots = conn.execute(
        "SELECT origin, destination, n_dates, n_priced "
        "FROM route_snapshot ORDER BY origin, destination"
    ).fetchall()
    assert [tuple(row) for row in snapshots] == [
        ("ICN", "KIX", 55, 50),
        ("KIX", "ICN", 55, 52),
    ]


def test_empty_month_is_recorded_as_not_operating_in_both_directions(conn):
    """``data={}``는 요청한 왕복 두 구간 모두에 대한 "결과 없음"이다."""
    empty = replace(
        _capture(),
        body=json.dumps({"code": "0000", "message": "SUCCESS", "data": {}}).encode(),
    )

    class Empty(_SavedRoundTrip):
        def fetch(self, o, d, trip_type, pos):
            return [empty]

    summary = runner.collect(conn, Empty(profile_dir=None), trip_type="RT", spacing=0)

    assert summary["no_service"] == 1 and summary["rows"] == 0
    snapshots = conn.execute(
        "SELECT origin, destination, is_operating FROM route_snapshot "
        "ORDER BY origin, destination"
    ).fetchall()
    assert [tuple(row) for row in snapshots] == [
        ("ICN", "KIX", 0),
        ("KIX", "ICN", 0),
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
    assert summary["rows"] == 110


# --- 노선 조사 ---------------------------------------------------------------

#: 2026-12-19 메인 예약 카드 공항 선택창의 DOM 행(출발지, 출발지별 일본 도착지).
STATIONS = RAW / "jejuair_stations_20261220.json"


def test_real_station_rows_give_korea_japan_routes():
    from ftd.adapter import load_route_policy
    from ftd.jejuair_adapter import offered_from_stations

    rows = json.loads(STATIONS.read_text())
    routes, airports = offered_from_stations(rows["departures"], rows["arrivals_by_origin"])
    texts = {f"{r.origin}-{r.destination}" for r in routes}

    assert len(routes) == 45
    # 광역 선택지 "서울(모든 공항)"은 출발지가 아니다.
    assert all(r.origin != "SEL" for r in routes)
    assert {"ICN-SDJ", "PUS-HKD", "PUS-SDJ", "CJU-KIX"} <= texts

    collected = load_route_policy("7C").apply(routes)
    assert len(collected) == 31
    assert all(r.origin != "CJU" for r in collected)
    assert airports["SDJ"]["country"] == "JP"
