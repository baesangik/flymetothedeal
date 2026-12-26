"""가격 조회 웹은 저장된 실제 진에어 응답으로 검증한다."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import date
from pathlib import Path

import httpx
import pytest

from ftd import db, web
from ftd.adapter import RawCapture
from ftd.jinair_adapter import JinAirAdapter
from ftd.trinity_adapter import TrinityAirwaysAdapter
from ftd.web import (
    AIRPORT_NAME_FALLBACK, CARRIER_NAMES, INDEX_HTML, OPEN_JAW_PER_ROUTE, _airport, create_app,
)

RAW = Path(__file__).parent / "fixtures" / "raw"
OUT = RAW / "jinair_icnkix_rt_20260909.json"
IN = RAW / "jinair_kixicn_rt_20260909.json"


class _ASGIClient:
    """네트워크 없이 ASGI 앱에 직접 요청하는 작은 테스트 클라이언트."""

    def __init__(self, app):
        self.app = app

    def get(self, path: str, **kwargs) -> httpx.Response:
        async def request() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.get(path, **kwargs)

        return asyncio.run(request())


def test_carrier_names_include_registered_adapters():
    assert CARRIER_NAMES == {
        "LJ": "진에어",
        "7C": "제주항공",
        "TW": "트리니티항공",
        "ZE": "이스타항공",
        "MM": "피치항공",
        "BX": "에어부산",
        "ZG": "집에어",
        "RF": "에어로케이",
    }


def test_every_carrier_has_an_icon():
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert [c for c in CARRIER_NAMES if f'<symbol id="al-{c}"' not in html] == []


def test_holidays_come_from_calendar_and_survive_an_outage(tmp_path, monkeypatch):
    calls = []

    def saved(url):
        calls.append(url)
        name = "kr" if "south_korea" in url else "jp"
        return (RAW / f"holidays_{name}_20261225.ics").read_text(encoding="utf-8")

    monkeypatch.setattr(web, "_fetch_text", saved)
    app = create_app(tmp_path / "none.db")
    client = _ASGIClient(app)
    got = client.get("/api/holidays").json()
    assert got["KR"]["2027-02-07"] == "설날"
    assert got["KR"]["2027-02-09"] == "설날 대체휴일"
    assert got["JP"]["2027-03-22"] == "춘분 대체휴일"
    assert "2027-05-08" not in got["KR"]  # 어버이날은 쉬는 날이 아니다
    assert not [n for n in got["JP"].values() if n.isascii()]

    client.get("/api/holidays")
    assert len(calls) == 2  # 나라마다 한 번만 받는다

    def down(url):
        raise OSError("down")

    monkeypatch.setattr(web, "_fetch_text", down)
    app.state.holidays = {k: (0, days) for k, (_, days) in app.state.holidays.items()}
    assert client.get("/api/holidays").json() == got
    assert _ASGIClient(create_app(tmp_path / "none.db")).get("/api/holidays").json() == {"KR": {}, "JP": {}}


def test_holiday_calendar_without_events_is_an_error():
    with pytest.raises(ValueError):
        web.parse_holidays("<html></html>")


def test_airport_display_fallback_fills_missing_name():
    """이스타항공 노선 API는 stationCode만 주고 이름이 없다(TKS 등). DB의
    airport.name은 항공사 응답으로만 채우므로(AGENTS.md) NULL로 남고, 화면
    표시에서만 AIRPORT_NAME_FALLBACK으로 보완한다."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT 'TKS' AS iata, NULL AS name, 'JP' AS country, "
        "NULL AS region, NULL AS tz"
    ).fetchone()

    assert row["name"] is None
    assert _airport(row, "TKS") == {
        "iata": "TKS",
        "name": AIRPORT_NAME_FALLBACK["TKS"],
        "country": "JP",
        "region": None,
        "tz": None,
    }
    # 마스터에 이미 있는 이름은 보조 매핑으로 덮지 않는다.
    named_row = conn.execute(
        "SELECT 'KIX' AS iata, '오사카/간사이' AS name, 'JP' AS country, "
        "NULL AS region, NULL AS tz"
    ).fetchone()
    assert _airport(named_row, "KIX")["name"] == "오사카/간사이"
    conn.close()


def _capture(path: Path, *, inbound: bool = False) -> RawCapture:
    return RawCapture(
        carrier="LJ",
        endpoint="calendar_rt_in" if inbound else "calendar_rt_out",
        captured_at="2026-09-09T00:00:00Z",
        request_url=(
            "https://fare.jinair.com/KIXICN/RT/KOR/KRW/totalamounts.json"
            if inbound
            else "https://fare.jinair.com/ICNKIX/RT/KOR/KRW/totalamounts.json"
        ),
        req_origin="KIX" if inbound else "ICN",
        req_destination="ICN" if inbound else "KIX",
        req_trip_type="RT",
        req_pos="KOR",
        req_currency="KRW",
        req_date_from="2026-09-09",
        req_date_to="2027-03-07",
        parser_version=JinAirAdapter.parser_version,
        http_status=200,
        content_type="application/json;charset=utf-8",
        body=path.read_bytes(),
    )


@pytest.fixture
def web_client(tmp_path):
    path = tmp_path / "web.db"
    conn = db.connect(path)
    db.upsert_airports(
        conn,
        [
            {"iata": "ICN", "name": "서울/인천", "country": "KR"},
            {"iata": "KIX", "name": "오사카/간사이", "country": "JP"},
        ],
    )
    adapter = JinAirAdapter(profile_dir=None)
    for capture in (_capture(OUT), _capture(IN, inbound=True)):
        capture_id = db.insert_raw_capture(conn, "saved-real-response", capture)
        rows = adapter.parse(capture)
        db.insert_price_obs(
            conn,
            capture_id,
            capture.captured_at,
            adapter.parser_version,
            rows,
            parsed_at="2026-09-09T00:01:00Z",
        )
    conn.close()
    yield _ASGIClient(create_app(path))


def test_index_is_simple_lowest_fare_search(web_client):
    text = web_client.get("/").text
    assert "최저가탐색" in text
    for label in ("알빠노", "n박 n일", "당일치기", "주말", "구간선택", "빨리", "어디든지", "검색",
                  "왕복", "다구간"):
        assert label in text
    assert "/api/lowest" in text
    assert "/api/detours" in text and "다른 도시 공항으로" in text
    for part in ("다음 최저가", "가는 날을 고르세요", "오는 날을 고르세요"):
        assert part in text
    assert "추천 여정" not in text  # 기간은 사용자가 두 날을 눌러서만 정한다


def test_lowest_gives_the_cheapest_round_trip_per_departure(web_client):
    """출발일별 최저 1건이 기존 조합 검색의 날짜별 최저와 같아야 한다."""
    common = {
        "origins": "ICN", "candidates": "KIX", "date_from": "2026-10-01",
        "date_to": "2026-11-30", "min_nights": 2, "max_nights": 7,
    }
    response = web_client.get("/api/lowest", params=common)
    assert response.status_code == 200
    [city] = response.json()["destinations"]
    assert city["airport"]["iata"] == "KIX"
    reference = web_client.get(
        "/api/legend-itinerary", params={**common, "destinations": "ICN", "max_visits": 1}
    ).json()
    assert city["journeys"]
    assert [(j["depart_date"], j["total_amount"]) for j in city["journeys"]] == [
        (d["depart_date"], d["total_amount"]) for d in reference["price_calendar"]
    ]
    for journey in city["journeys"]:
        assert 2 <= journey["nights"] <= 7
        assert journey["route"] == ["ICN", "KIX", "ICN"]
        assert len(journey["obs_ids"]) == 2 and all(journey["obs_ids"])
        assert all(day > journey["last_date"] for day in journey["same_price_returns"])


def test_lowest_trips_and_touch_agree_with_the_itinerary_search(web_client):
    """날짜 짝마다의 총액과 touch 조회가 기존 조합 검색과 같은 값이어야 한다."""
    common = {"origins": "ICN", "candidates": "KIX", "min_nights": 2, "max_nights": 7}
    window = {"date_from": "2026-10-01", "date_to": "2026-10-20"}
    trips = {
        (depart, back): total
        for depart, back, total, _ in web_client.get(
            "/api/lowest", params={**common, **window}).json()["trips"]
    }
    reference = web_client.get("/api/legend-itinerary", params={
        **common, **window, "destinations": "ICN", "max_visits": 1, "limit": 200,
    }).json()
    assert reference["n_combinations"] == len(trips) <= 200
    assert trips == {
        (j["depart_date"], j["last_date"]): j["total_amount"] for j in reference["journeys"]
    }

    day = "2026-10-10"
    [city] = web_client.get(
        "/api/lowest", params={**common, **window, "touch": day}).json()["destinations"]
    got = {(j["depart_date"], j["last_date"]): j["total_amount"] for j in city["journeys"]}
    assert got == {pair: total for pair, total in trips.items() if day in pair}
    assert {pair.index(day) for pair in got} == {0, 1}


def test_lowest_weekend_stays_within_friday_to_sunday(web_client):
    response = web_client.get("/api/lowest", params={
        "origins": "ICN", "candidates": "KIX", "max_nights": 2, "weekend": "true",
    })
    assert response.status_code == 200
    [city] = response.json()["destinations"]
    assert city["journeys"]
    for journey in city["journeys"]:
        days = [journey["depart_date"], journey["last_date"], *journey["same_price_returns"]]
        assert all(date.fromisoformat(day).weekday() >= 4 for day in days)
        assert journey["nights"] <= 2


def test_lowest_rejects_unknown_airport(web_client):
    response = web_client.get("/api/lowest", params={"origins": "ICN", "candidates": "ZZZ"})
    assert response.status_code == 422


def test_lowest_multi_needs_two_cities_and_one_airline_serving_both(web_client):
    base = {"origins": "ICN", "multi": "true"}
    one = web_client.get("/api/lowest", params={**base, "candidates": "KIX"})
    assert one.status_code == 422 and "2곳" in one.json()["detail"]
    other = web_client.get(
        "/api/lowest", params={**base, "candidates": "KIX,FUK", "include": "NRT"})
    assert other.status_code == 422


@pytest.fixture
def two_city_client(tmp_path, monkeypatch):
    """트리니티 실응답 CJJ-KIX, CJJ-FUK와 저장한 환율을 넣은 앱."""
    path = tmp_path / "multi.db"
    conn = db.connect(path)
    db.upsert_airports(conn, [
        {"iata": "CJJ", "name": "청주", "country": "KR"},
        {"iata": "KIX", "name": "오사카/간사이", "country": "JP"},
        {"iata": "FUK", "name": "후쿠오카", "country": "JP"},
    ])
    adapter = TrinityAirwaysAdapter(profile_dir=None)
    for name, city, start in (
        ("trinity_cjjkix_rt_20260910.json", "KIX", "2026-09-10"),
        ("trinity_cjjfuk_rt_20260913.json", "FUK", "2026-09-13"),
    ):
        capture = RawCapture(
            carrier="TW", endpoint="calendar_rt", captured_at=f"{start}T01:00:00Z",
            request_url="https://www.trinityairways.com/ajax/booking/getLowestFare",
            request_method="POST",
            request_body=(
                "tripType=RT&bookingType=HI&currency=KRW&depAirport=CJJ&"
                f"arrAirport={city}&baseDeptAirportCode=CJJ"
            ),
            req_origin="CJJ", req_destination=city, req_trip_type="RT", req_pos="KOR",
            req_currency="KRW", req_date_from=start, req_date_to="2027-03-28",
            parser_version=adapter.parser_version, http_status=200,
            content_type="application/json", body=(RAW / name).read_bytes(),
        )
        capture_id = db.insert_raw_capture(conn, "saved-real-response", capture)
        db.insert_price_obs(
            conn, capture_id, capture.captured_at, adapter.parser_version,
            adapter.parse(capture), parsed_at="2026-09-13T01:01:00Z",
        )
    conn.close()

    saved = (RAW / "fx_jpykrw_20261224.json").read_text(encoding="utf-8")
    monkeypatch.setattr(web, "_fetch_text", lambda url: saved)
    return _ASGIClient(create_app(path))


def test_detours_beat_the_direct_round_trip_of_the_same_days(two_city_client):
    asked = {"origins": "CJJ", "destinations": "KIX", "via": "KIX,FUK",
             "min_nights": 1, "max_nights": 5}
    rows = two_city_client.get("/api/detours", params=asked).json()["detours"]
    assert rows
    direct = {}
    for day in {row["depart_date"] for row in rows}:
        trips = two_city_client.get("/api/lowest", params={
            "origins": "CJJ", "candidates": "KIX", "min_nights": 1, "max_nights": 5,
            "touch": day}).json()["trips"]
        direct |= {(a, b): total for a, b, total, _ in trips}
    for row in rows:
        assert row["target"] == "KIX" and "FUK" in row["route"]
        assert row["route"] in (["CJJ", "FUK", "KIX", "FUK", "CJJ"],
                                ["CJJ", "KIX", "FUK", "CJJ"], ["CJJ", "FUK", "KIX", "CJJ"])
        rides = 2 if len(row["route"]) == 5 else 1
        assert row["rail"]["yen"] == 16_020 * rides
        assert row["rail"]["minutes"] == 150 * rides
        assert sum(row["amounts"]) == row["total_amount"]
        assert row["estimate_amount"] == row["total_amount"] + row["rail"]["amount"]
        assert row["direct_amount"] == direct[row["depart_date"], row["last_date"]]
        assert row["saving_amount"] == row["direct_amount"] - row["estimate_amount"]
        assert row["saving_amount"] >= 10_000
        assert all(row["obs_ids"]) and all(row["direct_obs_ids"])
    # 철도로 못 가는 목적지에는 우회가 없다.
    assert two_city_client.get(
        "/api/detours", params=asked | {"destinations": "OKA"}).json()["detours"] == []


def test_lowest_multi_joins_two_cities_on_one_airline(two_city_client):
    """들어가는 도시와 나오는 도시가 다른 여정을 만든다."""
    data = two_city_client.get("/api/lowest", params={
        "origins": "CJJ", "candidates": "KIX,FUK", "multi": "true",
        "min_nights": 1, "max_nights": 5,
    }).json()
    assert [d["visits"] for d in data["destinations"]] == [
        ["FUK"], ["FUK", "KIX"], ["KIX", "FUK"], ["KIX"]]
    for destination in data["destinations"]:
        assert 0 < len(destination["journeys"]) <= OPEN_JAW_PER_ROUTE
        for journey in destination["journeys"]:
            assert journey["route"] == ["CJJ", *destination["visits"], "CJJ"]
            assert journey["carrier"] == "TW"
            assert sum(journey["amounts"]) == journey["total_amount"]
            assert 1 <= journey["nights"] <= 5
            assert all(journey["obs_ids"])
            # 철도비는 항공 총액에 섞지 않고, 더한 예상가를 따로 준다.
            if len(destination["visits"]) == 1:  # 왕복도 함께 나오고 철도비가 없다
                assert journey["rail"] is None
                assert journey["estimate_amount"] == journey["total_amount"]
                continue
            assert journey["rail"]["kind"] == "신칸센"
            assert journey["rail"]["amount"] == round(journey["rail"]["yen"] * 8.2416 / 100) * 100
            assert journey["estimate_amount"] == (
                journey["total_amount"] + journey["rail"]["amount"])
    assert data["rate"] == {"krw_per_jpy": 8.2416, "day": "2026-12-24"}
    assert data["no_rail"] == []
    assert min(total for *_, total, _ in data["trips"]) == min(
        j["estimate_amount"] for d in data["destinations"] for j in d["journeys"])


def test_classic_has_search_interface(web_client):
    response = web_client.get("/classic")
    assert response.status_code == 200
    assert "출발 공항" in response.text
    assert "가격 확인" in response.text
    assert "편명·실제 출발 시각·도착 시각은 아직 수집하지 않아" in response.text
    # 공항 선택은 국가별 드롭다운 + 선택한 공항 태그 박스다(select multiple 아님).
    assert '<div class="picker" id="origin-picker">' in response.text
    assert '<div class="picker" id="destination-picker">' in response.text
    assert 'data-role="chips"' in response.text
    assert 'data-role="picker"' in response.text
    # 드롭다운 항목은 국가로 묶어서 정렬한다.
    assert "groupByCountry" in response.text
    assert "<optgroup" in response.text


def test_airports_come_from_database(web_client):
    response = web_client.get("/api/airports")
    assert response.status_code == 200
    airports = response.json()["airports"]
    assert [(row["iata"], row["name"]) for row in airports] == [
        ("KIX", "오사카/간사이"),
        ("ICN", "서울/인천"),
    ]
    assert [row["city"] for row in airports] == ["오사카", "서울"]
    assert all(row["price_count"] > 0 for row in airports)
    assert response.json()["routes"] == [
        {"origin": "ICN", "destination": "KIX"},
        {"origin": "KIX", "destination": "ICN"},
    ]


def test_prices_returns_both_directions_and_capture_details(web_client):
    response = web_client.get("/api/prices", params={"origin": "icn", "destination": "kix"})
    assert response.status_code == 200
    payload = response.json()
    assert len(payload["routes"]) == 1
    route = payload["routes"][0]

    assert route["origin"] == {
        "iata": "ICN", "name": "서울/인천", "country": "KR", "region": None, "tz": None,
    }
    assert route["outbound"]["count"] == 180
    assert route["outbound"]["lowest_amount"] == 78_000
    assert route["return"]["count"] == 180
    assert route["return"]["lowest_amount"] == 111_900

    row = route["outbound"]["observations"][0]
    assert row["carrier"] == "LJ"
    assert row["carrier_name"] == "진에어"
    assert row["trip_type"] == "RT_OUT"
    assert row["capture"]["endpoint"] == "calendar_rt_out"
    assert row["capture"]["http_status"] == 200
    assert row["capture"]["body_sha256"]


def test_prices_accepts_multiple_origins_and_destinations(web_client):
    response = web_client.get(
        "/api/prices", params={"origin": "ICN,KIX", "destination": "KIX,ICN"}
    )
    assert response.status_code == 200
    payload = response.json()
    pairs = {(r["origin"]["iata"], r["destination"]["iata"]) for r in payload["routes"]}
    # ICN->ICN, KIX->KIX는 출발지=도착지라 제외되고 나머지 조합만 남는다.
    assert pairs == {("ICN", "KIX"), ("KIX", "ICN")}
    # 결과는 (가는 편 최저 + 오는 편 최저) 오름차순이어야 한다.
    totals = [
        r["outbound"]["lowest_amount"] + r["return"]["lowest_amount"] for r in payload["routes"]
    ]
    assert totals == sorted(totals)


def test_prices_date_filter_is_inclusive(web_client):
    response = web_client.get(
        "/api/prices",
        params={
            "origin": "ICN",
            "destination": "KIX",
            "date_from": "2026-09-15",
            "date_to": "2026-09-15",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    outbound = payload["routes"][0]["outbound"]
    assert [row["travel_date"] for row in outbound["observations"]] == ["2026-09-15"]
    assert outbound["observations"][0]["amount"] == 78_000


@pytest.mark.parametrize(
    "params,detail",
    [
        ({"origin": "IC", "destination": "KIX"}, "3자리 IATA"),
        ({"origin": "ICN", "destination": "ICN"}, "달라야"),
        (
            {
                "origin": "ICN",
                "destination": "KIX",
                "date_from": "2026-10-02",
                "date_to": "2026-10-01",
            },
            "늦을 수 없습니다",
        ),
    ],
)
def test_prices_rejects_invalid_search(web_client, params, detail):
    response = web_client.get("/api/prices", params=params)
    assert response.status_code == 422
    assert detail in response.json()["detail"]


def test_airports_report_collected_carriers(web_client):
    assert web_client.get("/api/airports").json()["carriers"] == [
        {"carrier": "LJ", "carrier_name": "진에어", "price_count": 360}
    ]


@pytest.mark.parametrize("fixture, names", [
    ("jinair_layers_20261220.json", ["도쿄/나리타"]),
    ("airbusan_cities_20261226.json", ["도쿄(나리타)", "도쿄(하네다)", "삿포로(신치토세)"]),
    ("zipair_routes_20261227.json", ["도쿄"]),
    ("aerok_routes_20261227.json", ["도쿄/나리타", "삿포로/신치토세"]),
    ("peach_routes_20261224.json", ["도쿄 (나리타)", "도쿄 (하네다)", "삿포로 (신치토세)"]),
])
def test_city_name_drops_the_airport_in_every_carrier_notation(fixture, names):
    """항공사마다 표기가 달라 2026-12-26에 도쿄가 두 도시로 갈라졌다."""
    text = (RAW / fixture).read_text(encoding="utf-8").replace("\\/", "/")
    assert all(name in text for name in names)
    assert {web.city_name(name) for name in names} <= {"도쿄", "삿포로"}


def test_itinerary_combines_a_round_trip_cheapest_first(web_client):
    response = web_client.get(
        "/api/itinerary",
        params={
            "stops": "icn,kix,icn",
            "date_from": "2026-10-01",
            "date_to": "2026-10-31",
            "min_nights": 3,
            "max_nights": 7,
            "limit": 5,
        },
    )
    assert response.status_code == 200
    payload = response.json()

    assert payload["query"]["stops"] == ["ICN", "KIX", "ICN"]
    assert payload["query"]["is_round_trip"] is True
    assert payload["n_combinations"] > len(payload["journeys"])
    totals = [journey["total_amount"] for journey in payload["journeys"]]
    assert totals == sorted(totals) and len(totals) == 5

    journey = payload["journeys"][0]
    assert journey == payload["cheapest"]
    assert journey["carrier"] == "LJ"
    assert journey["carrier_name"] == "진에어"
    assert journey["stops"] == ["ICN", "KIX", "ICN"]
    assert [leg["origin"] for leg in journey["legs"]] == ["ICN", "KIX"]
    dates = [leg["travel_date"] for leg in journey["legs"]]
    assert dates == sorted(dates)
    assert 3 <= journey["nights"][0] <= 7
    assert journey["total_amount"] == sum(leg["amount"] for leg in journey["legs"])
    assert all(leg["obs_id"] and leg["observed_at"] for leg in journey["legs"])
    assert all(leg["price_kind"] == "calendar" for leg in journey["legs"])

    assert [day["depart_date"] for day in payload["price_calendar"]] == sorted(
        day["depart_date"] for day in payload["price_calendar"]
    )
    assert payload["cheapest_by_carrier"][0]["carrier"] == "LJ"
    assert payload["latest_observed_at"] == "2026-09-09T00:00:00Z"
    assert "한 항공사로만" in payload["rules"]["same_carrier"]
    assert payload["rules"]["flight_number"] == "현재 수집하지 않음"


def test_itinerary_accepts_multiple_candidates_per_stop(web_client):
    """``|``로 구분한 경유지 중복선택은 구체 경로별로 조합한 뒤 하나로 합친다."""
    single = web_client.get(
        "/api/itinerary",
        params={
            "stops": "icn,kix,icn",
            "date_from": "2026-10-01",
            "date_to": "2026-10-31",
            "min_nights": 3,
            "max_nights": 7,
            "limit": 5,
        },
    ).json()
    multi = web_client.get(
        "/api/itinerary",
        params={
            # NRT는 수집된 관측이 없어 그 경로는 조합되지 않는다.
            "stops": "icn,kix|nrt,icn",
            "date_from": "2026-10-01",
            "date_to": "2026-10-31",
            "min_nights": 3,
            "max_nights": 7,
            "limit": 5,
        },
    ).json()

    assert multi["query"]["stop_candidates"] == [["ICN"], ["KIX", "NRT"], ["ICN"]]
    assert sorted(multi["query"]["stop_combinations"]) == sorted(
        [["ICN", "KIX", "ICN"], ["ICN", "NRT", "ICN"]]
    )
    # 후보 경로가 둘이라 단일 경로를 뜻하는 필드는 비운다.
    assert multi["query"]["stops"] is None
    assert multi["query"]["is_round_trip"] is None

    # NRT 경로는 후보가 없으니 결과는 KIX 단일 경로와 같아야 한다.
    assert [j["total_amount"] for j in multi["journeys"]] == [
        j["total_amount"] for j in single["journeys"]
    ]
    assert multi["cheapest"]["total_amount"] == single["cheapest"]["total_amount"]
    # NRT 경로는 후보가 아예 없어 조합 수에 아무것도 더하지 않는다.
    assert multi["n_combinations"] == single["n_combinations"]


def test_itinerary_reports_legs_without_collected_prices(web_client):
    response = web_client.get(
        "/api/itinerary", params={"stops": "ICN,KIX,NRT"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["journeys"] == []
    assert payload["cheapest"] is None
    assert any("KIX->NRT" in line for line in payload["unavailable"])


def test_itinerary_carrier_filter_without_matches_is_empty(web_client):
    payload = web_client.get(
        "/api/itinerary", params={"stops": "ICN,KIX,ICN", "carriers": "7C"}
    ).json()
    assert payload["query"]["carriers"] == ["7C"]
    assert payload["journeys"] == []
    assert payload["n_carriers"] == 0


@pytest.mark.parametrize(
    "params,detail",
    [
        ({"stops": "ICN"}, "2개 이상"),
        ({"stops": "ICN,ICN"}, "출발지와 도착지가 같다"),
        ({"stops": "ICN,KIX", "sort": "cheap"}, "sort="),
        (
            {"stops": "ICN,KIX", "date_from": "2026-10-05", "date_to": "2026-10-01"},
            "date_from",
        ),
    ],
)
def test_itinerary_rejects_invalid_query(web_client, params, detail):
    response = web_client.get("/api/itinerary", params=params)
    assert response.status_code == 422
    assert detail in response.json()["detail"]


def test_legend_itinerary_combines_required_visit_with_real_fares(web_client):
    response = web_client.get(
        "/api/legend-itinerary",
        params={
            "origins": "ICN",
            "required": "KIX",
            "destinations": "ICN",
            "date_from": "2026-10-01",
            "date_to": "2026-10-31",
            "min_nights": 3,
            "max_nights": 7,
            "max_visits": 1,
            "limit": 5,
        },
    )
    assert response.status_code == 200
    payload = response.json()

    assert payload["query"]["required_visits"] == ["KIX"]
    assert payload["query"]["candidate_visits"] == []
    assert payload["n_path_patterns"] == 1
    assert payload["journeys"]
    journey = payload["journeys"][0]
    assert journey["route"] == ["ICN", "KIX", "ICN"]
    assert journey["unique_visit_count"] == 1
    assert journey["returns_to_first_visit"] is False
    assert [step["mode"] for step in journey["steps"]] == ["flight", "flight"]
    assert all(step["obs_id"] for step in journey["steps"])
    assert journey["total_amount"] == sum(step["amount"] for step in journey["steps"])
    assert "비용과 이동 시간" in payload["rules"]["ground"]


def test_legend_itinerary_allows_candidates_without_required_visit(web_client):
    response = web_client.get(
        "/api/legend-itinerary",
        params={
            "origins": "ICN",
            "candidates": "KIX",
            "destinations": "ICN",
            "date_from": "2026-10-01",
            "date_to": "2026-10-31",
            "limit": 1,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["query"]["required_visits"] == []
    assert payload["query"]["candidate_visits"] == ["KIX"]
    assert payload["journeys"][0]["route"] == ["ICN", "KIX", "ICN"]


def test_legend_itinerary_requires_at_least_one_visit_source(web_client):
    response = web_client.get(
        "/api/legend-itinerary",
        params={"origins": "ICN", "destinations": "ICN"},
    )
    assert response.status_code == 422
    assert "하나 이상" in response.json()["detail"]


def test_legend_itinerary_rejects_unknown_airport(web_client):
    response = web_client.get(
        "/api/legend-itinerary",
        params={"origins": "ICN", "required": "NRT", "destinations": "ICN"},
    )
    assert response.status_code == 422
    assert "공항 마스터에 없는 공항" in response.json()["detail"]


def test_classic_has_legend_itinerary_interface(web_client):
    text = web_client.get("/classic").text
    assert "레전드 동선" in text
    assert '<form id="journey-form">' in text
    assert "필수 방문지" in text
    assert "필수 방문지 없음" in text
    assert "추가 방문 후보" in text
    assert "최대 방문지 수" in text
    assert "항공 구간 사이 최소 일수" in text
    assert "/api/legend-itinerary" in text
    assert "한 항공사로만" in text


def test_health_reports_empty_missing_database(tmp_path):
    client = _ASGIClient(create_app(tmp_path / "missing.db"))
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert not (tmp_path / "missing.db").exists()
