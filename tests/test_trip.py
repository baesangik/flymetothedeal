"""여정 추천. 표는 저장소의 실제 파일로, 후보는 저장된 실제 응답으로 본다."""

from __future__ import annotations

from datetime import date
from itertools import permutations
from pathlib import Path

import pytest

from ftd import flightcheck, itinerary, rail, trip
from tests.test_web import _ASGIClient, web_client  # noqa: F401  (저장된 진에어 응답이 든 웹)

TODAY = date(2026, 12, 27)


def test_table_covers_every_place_and_gateway():
    places, table = trip.places(), trip._table()
    assert {rail.city(code) for code in trip.gateways()} <= set(places)
    for key, (yen, minutes, kind) in table["links"].items():
        a, b = key.split("-")
        assert a in places and b in places and a != b, key
        assert f"{b}-{a}" not in table["links"]
        assert not {a, b} <= {rail.city(c) for c in trip.gateways()}, f"{key}는 rail.toml에 있다"
        assert 200 <= yen <= 20_000 and 10 <= minutes <= 300, key
        assert kind in (*rail.KINDS, "버스"), key
    paths = trip._paths(TODAY)
    for a, b in permutations(places, 2):
        hops = paths[a, b]
        assert hops[0].origin == a and hops[-1].destination == b
        assert all(x.destination == y.origin for x, y in zip(hops, hops[1:]))


def test_best_route_visits_everything_and_no_order_is_better():
    wanted = ("도쿄", "후지산", "나가노", "교토")
    route = trip.best_route("도쿄", wanted, "나고야", TODAY)
    assert route.stops[0] == "도쿄" and route.stops[-1] == "나고야"
    assert set(wanted) <= set(route.stops)

    def cost(hops):
        return sum(h.yen + trip.YEN_PER_MINUTE * h.minutes for h in hops)

    paths = trip._paths(TODAY)
    for order in permutations(wanted[1:]):
        stops = ("도쿄", *order, "나고야")
        assert cost(route.hops) <= sum(cost(paths[a, b]) for a, b in zip(stops, stops[1:]))


def test_night_arrival_is_bad_and_dawn_is_fine():
    """2026-12-27 구글에서 본 실제 편: 피치 MM808 하네다 00:55, MM716 간사이 05:15, 진에어 LJ721 나리타 09:55."""
    assert trip.arrival_ok("HND", "00:55") is False
    assert trip.arrival_ok("KIX", "05:15") is True
    assert trip.arrival_ok("NRT", "09:55") is True
    assert trip.arrival_ok("KIX", "03:30") is False
    assert trip.arrival_ok("FSZ", "09:00") is None      # 표에 없는 공항은 판단하지 않는다


def test_departure_is_bad_only_when_stuck_for_hours():
    assert trip.departure_ok("NGO", "15:00") is True
    assert trip.departure_ok("HND", "02:00") is True     # 막차로 가서 한 시간 반
    assert trip.departure_ok("HND", "05:30") is False    # 첫차로는 늦고 막차로는 다섯 시간
    assert trip.departure_ok("FSZ", "10:00") is None


def _params(**more):
    return {"origins": "ICN", "places": "교토,나라", "date_from": "2026-10-01",
            "date_to": "2026-11-30", "min_nights": 3, "max_nights": 5, **more}


def test_api_recommends_from_saved_fares(web_client):
    """진에어 ICN↔KIX만 있으므로 오사카로 드나들며 교토와 나라를 도는 여정이 나온다."""
    response = web_client.get("/api/trip", params=_params())
    assert response.status_code == 200
    first, *rest = response.json()["trips"]
    assert not rest                      # 동선이 하나뿐이면 같은 것을 이름만 바꿔 또 내지 않는다
    assert first["style"] == "cheap"
    assert first["route"] == ["ICN", "KIX", "KIX", "ICN"]
    assert first["stops"][0] == first["stops"][-1] == "오사카" and first["extra"] == ["오사카"]
    assert set(first["stops"]) == {"오사카", "교토", "나라"}
    assert first["plain"] is None
    assert first["total_amount"] == sum(first["amounts"])
    assert first["estimate_amount"] == first["total_amount"] + first["ground"]["amount"]

    # 이동비가 같으므로 항공 총액은 보통 왕복 검색의 최저와 같아야 한다.
    low = web_client.get("/api/lowest", params={
        "origins": "ICN", "candidates": "KIX", "date_from": "2026-10-01", "date_to": "2026-11-30",
        "min_nights": 3, "max_nights": 5}).json()
    assert first["total_amount"] == min(j["total_amount"] for j in low["destinations"][0]["journeys"])
    for row in (first, *first["others"]):
        assert "2026-10-01" <= row["depart_date"] <= "2026-11-30"
        assert 3 <= row["nights"] <= 5


@pytest.mark.parametrize("places", ["", "평양", ",".join(list(trip.places())[:trip.MAX_PLACES + 1])])
def test_api_rejects_places_it_cannot_plan(web_client, places):
    assert web_client.get("/api/trip", params=_params(places=places)).status_code == 422


def test_check_never_reads_a_failure_as_sold_out(web_client, monkeypatch):
    def blocked(self, *key):
        raise flightcheck.Unavailable("막힘")

    monkeypatch.setattr(flightcheck.Checker, "_search", blocked)
    row = web_client.get("/api/trip", params=_params()).json()["trips"][0]
    got = web_client.get("/api/trip/check", params={"obs": ",".join(map(str, row["obs_ids"]))})
    assert got.status_code == 200
    assert got.json() == {"checked": False, "reason": "막힘", "out": [], "back": [], "gap_amount": None}
    assert web_client.get("/api/trip/check", params={"obs": "999999,999998"}).status_code == 404
    swapped = ",".join(map(str, reversed(row["obs_ids"])))
    assert web_client.get("/api/trip/check", params={"obs": swapped}).status_code == 422


def test_checker_remembers_answers_and_stops_at_the_daily_limit(monkeypatch):
    checker, asked = flightcheck.Checker(), []
    monkeypatch.setattr(checker, "_search", lambda *key: asked.append(key) or ([], []))
    for _ in range(2):
        checker.round_trip("LJ", "PUS", "NRT", "2027-05-07", "2027-05-14")
    assert len(asked) == 1

    monkeypatch.setattr(flightcheck, "SPACING_S", 0)
    monkeypatch.setattr(flightcheck, "DAILY_LIMIT", 2)
    checker._tick(), checker._tick()
    with pytest.raises(flightcheck.Unavailable):
        checker._tick()


def test_google_url_matches_the_screens_seen_on_20261227():
    """브라우저에서 피치 다구간 화면이 열리는 것을 확인한 주소."""
    assert flightcheck.google_url(
        [("2027-05-11", "ICN", "HND"), ("2027-05-18", "NGO", "GMP")], "MM"
    ) == ("https://www.google.com/travel/flights/search?tfs=CBwQAhokEgoyMDI3LTA1LTExKAAyAk1NagcIARIDSUNO"
          "cgcIARIDSE5EGiQSCjIwMjctMDUtMTgoADICTU1qBwgBEgNOR09yBwgBEgNHTVBAAUgBmAED&hl=ko&gl=KR&curr=KRW")


def test_route_page_is_separate_from_the_front_page(web_client):
    page, front = web_client.get("/route"), web_client.get("/").text
    assert page.status_code == 200 and "/api/trip/check" in page.text
    assert "/api/trip" not in front and "여행지" not in front
