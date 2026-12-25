"""다구간 여정 조합을 저장된 실제 항공사 응답으로 검증한다.

가짜 항공편을 만들지 않는다. 후보 가격은 ``tests/fixtures/raw``의 실응답을
어댑터 ``parse``에 그대로 넣어 나온 행이다(진에어 ICN↔KIX, 트리니티
ICN↔KIX·CJJ↔KIX). 기대값도 숫자를 적어 두지 않고, 같은 후보 집합을 중첩 루프로
푼 참조 구현과 맞춘다 — 알고리즘이 바뀌어도 "제약과 최저가 순서"만 본다.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from itertools import product
from pathlib import Path

import pytest

from ftd import db, itinerary
from ftd.adapter import RawCapture
from ftd.itinerary import JourneyQuery, LegQuery, QueryError, search
from ftd.jinair_adapter import JinAirAdapter
from ftd.trinity_adapter import TrinityAirwaysAdapter

RAW = Path(__file__).parent / "fixtures" / "raw"


def _jinair_capture(name: str, origin: str, destination: str) -> RawCapture:
    return RawCapture(
        carrier="LJ",
        endpoint="calendar_rt_out" if origin == "ICN" else "calendar_rt_in",
        captured_at="2026-09-09T00:00:00Z",
        request_url=(
            f"https://fare.jinair.com/{origin}{destination}/RT/KOR/KRW/totalamounts.json"
        ),
        req_origin=origin,
        req_destination=destination,
        req_trip_type="RT",
        req_pos="KOR",
        req_currency="KRW",
        req_date_from="2026-09-09",
        req_date_to="2027-03-07",
        parser_version=JinAirAdapter.parser_version,
        http_status=200,
        content_type="application/json;charset=utf-8",
        body=(RAW / name).read_bytes(),
    )


def _trinity_capture(name: str, origin: str, destination: str) -> RawCapture:
    return RawCapture(
        carrier="TW",
        endpoint="calendar_rt",
        captured_at="2026-09-10T01:00:00Z",
        request_url="https://www.trinityairways.com/ajax/booking/getLowestFare",
        request_method="POST",
        request_body=(
            f"tripType=RT&bookingType=HI&currency=KRW&depAirport={origin}&"
            f"arrAirport={destination}&baseDeptAirportCode={origin}"
        ),
        req_origin=origin,
        req_destination=destination,
        req_trip_type="RT",
        req_pos="KOR",
        req_currency="KRW",
        req_date_from="2026-09-10",
        req_date_to="2027-03-28",
        parser_version=TrinityAirwaysAdapter.parser_version,
        http_status=200,
        content_type="application/json",
        body=(RAW / name).read_bytes(),
    )


#: (capture, 그 capture를 파싱할 어댑터). 실제 수집처럼 어댑터가 행을 만든다.
CAPTURES = (
    (_jinair_capture("jinair_icnkix_rt_20260909.json", "ICN", "KIX"), JinAirAdapter),
    (_jinair_capture("jinair_kixicn_rt_20260909.json", "KIX", "ICN"), JinAirAdapter),
    (_trinity_capture("trinity_icnkix_rt_20260910.json", "ICN", "KIX"),
     TrinityAirwaysAdapter),
    (_trinity_capture("trinity_cjjkix_rt_20260910.json", "CJJ", "KIX"),
     TrinityAirwaysAdapter),
)


@pytest.fixture(scope="module")
def fares() -> list[itinerary.Fare]:
    """실응답에서 나온 판매 가능한 가격만 후보로 옮긴다."""
    rows: list[itinerary.Fare] = []
    for capture, adapter_type in CAPTURES:
        for index, obs in enumerate(adapter_type(profile_dir=None).parse(capture)):
            if obs.amount is None:          # 그날 안 파는 날짜는 후보가 아니다
                continue
            rows.append(itinerary.Fare(
                carrier=obs.carrier,
                origin=obs.origin,
                destination=obs.destination,
                travel_date=obs.travel_date,
                amount=obs.amount,
                currency=obs.currency,
                point_of_sale=obs.point_of_sale,
                trip_type=obs.trip_type,
                price_kind=obs.price_kind,
                obs_id=len(rows) + index + 1,
                observed_at=capture.captured_at,
            ))
    return rows


# ---------------------------------------------------------------------------
# 참조 구현: 제약을 중첩 루프로 그대로 푼다
# ---------------------------------------------------------------------------


def _by_leg(fares, legs, *, carrier=None, date_from=None, date_to=None):
    """구간별 ``{(항공사, 날짜): 최저 금액}``. 알고리즘을 쓰지 않고 직접 고른다."""
    slots = []
    for leg in legs:
        slot: dict[tuple[str, date], int] = {}
        for fare in fares:
            if (fare.origin, fare.destination) != leg:
                continue
            if carrier is not None and fare.carrier != carrier:
                continue
            if date_from and fare.travel_date < date_from:
                continue
            if date_to and fare.travel_date > date_to:
                continue
            key = (fare.carrier, fare.travel_date)
            slot[key] = min(fare.amount, slot.get(key, fare.amount))
        slots.append(slot)
    return slots


def brute_force(fares, legs, *, date_from=None, date_to=None, min_nights=0,
                max_nights=None, same_carrier=True):
    """모든 조합을 만들어 제약을 확인하고 (총액, 날짜, 항공사)로 돌려준다."""
    slots = _by_leg(fares, legs, date_from=date_from, date_to=date_to)
    found = []
    for chosen in product(*[sorted(slot.items()) for slot in slots]):
        carriers = {carrier for (carrier, _), _ in chosen}
        if same_carrier and len(carriers) > 1:
            continue
        dates = [day for (_, day), _ in chosen]
        gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
        if any(gap < min_nights for gap in gaps):
            continue
        if max_nights is not None and any(gap > max_nights for gap in gaps):
            continue
        total = sum(amount for _, amount in chosen)
        found.append((total, tuple(dates), sorted(carriers)[0]))
    return sorted(found)


ROUND_TRIP = (("ICN", "KIX"), ("KIX", "ICN"))


# ---------------------------------------------------------------------------
# 후보 집합 자체
# ---------------------------------------------------------------------------


def test_candidate_fares_come_from_real_responses(fares):
    directions = {(fare.carrier, fare.origin, fare.destination) for fare in fares}
    assert directions == {
        ("LJ", "ICN", "KIX"), ("LJ", "KIX", "ICN"),
        ("TW", "ICN", "KIX"), ("TW", "KIX", "ICN"),
        ("TW", "CJJ", "KIX"), ("TW", "KIX", "CJJ"),
    }
    assert all(isinstance(fare.amount, int) and fare.amount > 0 for fare in fares)
    assert {fare.currency for fare in fares} == {"KRW"}
    assert {fare.price_kind for fare in fares} == {"calendar"}


@pytest.mark.parametrize("amount", [0, None, 78_000.5, "78000"])
def test_fare_rejects_amounts_that_are_not_positive_integers(amount):
    with pytest.raises(QueryError):
        itinerary.Fare(
            carrier="LJ", origin="ICN", destination="KIX",
            travel_date="2026-10-06", amount=amount,
        )


# ---------------------------------------------------------------------------
# 규칙 1: 다음 구간은 앞 구간보다 먼저 출발할 수 없다
# ---------------------------------------------------------------------------


def test_next_leg_never_departs_before_the_previous_one(fares):
    result = search(fares, JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], date_from="2026-10-01", date_to="2026-10-31", limit=50,
    ))

    assert result.journeys
    for journey in result.journeys:
        assert list(journey.dates) == sorted(journey.dates)
        assert all(night >= 0 for night in journey.nights)


def test_stay_bounds_are_enforced_on_every_gap(fares):
    query = JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], date_from="2026-10-01", date_to="2026-10-31",
        min_nights=3, max_nights=5, limit=50,
    )
    result = search(fares, query)
    reference = brute_force(fares, ROUND_TRIP, date_from=date(2026, 10, 1),
                            date_to=date(2026, 10, 31), min_nights=3, max_nights=5)

    assert result.journeys
    assert all(3 <= night <= 5 for journey in result.journeys for night in journey.nights)
    assert result.n_combinations == len(reference)


def test_same_day_connection_is_allowed_by_default(fares):
    """시각을 수집하지 않으므로 하한은 "같은 날"이다. 0일 조합이 실제로 나온다."""
    result = search(fares, JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], date_from="2026-10-01", date_to="2026-10-31", limit=200,
    ))
    assert any(0 in journey.nights for journey in result.journeys)


# ---------------------------------------------------------------------------
# 규칙 2: 한 여정은 한 항공사로만
# ---------------------------------------------------------------------------


def test_only_one_carrier_per_journey_even_when_mixing_would_be_cheaper(fares):
    """실측 창: 섞으면 222,100원인데 한 항공사로는 238,930원이 최저다.

    편도 관측이 없어 구간 가격이 왕복 구성가격이므로, 더 싸 보여도 섞지 않는다.
    """
    window = dict(date_from=date(2026, 10, 21), date_to=date(2026, 11, 19))
    mixed = brute_force(fares, ROUND_TRIP, same_carrier=False, **window)
    single = brute_force(fares, ROUND_TRIP, same_carrier=True, **window)
    assert mixed[0][0] < single[0][0]        # 데이터에 실제로 더 싼 혼합 조합이 있다

    result = search(fares, JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], date_from=window["date_from"],
        date_to=window["date_to"], limit=20,
    ))

    assert result.cheapest.total_amount == single[0][0]
    for journey in result.journeys:
        assert {fare.carrier for fare in journey.fares} == {journey.carrier}


def test_carrier_filter_limits_candidates(fares):
    result = search(fares, JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], date_from="2026-10-01", date_to="2026-10-31",
        carriers=frozenset({"TW"}), limit=10,
    ))
    assert result.journeys
    assert {journey.carrier for journey in result.journeys} == {"TW"}


# ---------------------------------------------------------------------------
# 최저가 순서
# ---------------------------------------------------------------------------


def test_cheapest_first_matches_the_reference_implementation(fares):
    window = dict(date_from=date(2026, 10, 1), date_to=date(2026, 10, 31))
    result = search(fares, JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], limit=10, **window,
    ))
    reference = brute_force(fares, ROUND_TRIP, **window)

    assert [journey.total_amount for journey in result.journeys] == [
        total for total, _, _ in reference[:10]
    ]
    assert result.cheapest.dates == reference[0][1]
    assert result.cheapest.carrier == reference[0][2]
    assert result.n_combinations == len(reference)


def test_three_leg_multi_city_is_cheapest_first(fares):
    window = dict(date_from=date(2026, 10, 1), date_to=date(2026, 11, 30))
    legs = (("ICN", "KIX"), ("KIX", "CJJ"), ("CJJ", "KIX"))
    result = search(fares, JourneyQuery.from_stops(
        ["ICN", "KIX", "CJJ", "KIX"], min_nights=1, max_nights=10, limit=5, **window,
    ))
    reference = brute_force(fares, legs, min_nights=1, max_nights=10, **window)

    assert [journey.total_amount for journey in result.journeys] == [
        total for total, _, _ in reference[:5]
    ]
    assert result.cheapest.stops == ("ICN", "KIX", "CJJ", "KIX")
    # KIX↔CJJ를 파는 항공사는 트리니티뿐이다. 진에어는 구간이 없다고 보고된다.
    assert {journey.carrier for journey in result.journeys} == {"TW"}
    assert any("LJ" in line and "KIX->CJJ" in line for line in result.unavailable)


def test_per_leg_windows_can_differ(fares):
    """구간마다 다른 날짜 창을 줄 수 있다(스카이스캐너 다구간처럼)."""
    query = JourneyQuery(legs=(
        LegQuery("ICN", "KIX", date_from=date(2026, 10, 5), date_to=date(2026, 10, 7)),
        LegQuery("KIX", "ICN", date_from=date(2026, 10, 20), date_to=date(2026, 10, 22)),
    ), limit=50)
    result = search(fares, query)

    assert result.journeys
    for journey in result.journeys:
        assert date(2026, 10, 5) <= journey.dates[0] <= date(2026, 10, 7)
        assert date(2026, 10, 20) <= journey.dates[1] <= date(2026, 10, 22)


def test_max_total_drops_pricier_journeys(fares):
    window = dict(date_from=date(2026, 10, 1), date_to=date(2026, 10, 31))
    reference = brute_force(fares, ROUND_TRIP, **window)
    cap = reference[0][0] + 1_000

    result = search(fares, JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], max_total=cap, limit=100, **window,
    ))

    assert result.journeys
    assert all(journey.total_amount <= cap for journey in result.journeys)
    assert len(result.journeys) == len([1 for total, _, _ in reference if total <= cap])


def test_limit_returns_the_cheapest_page(fares):
    window = dict(date_from=date(2026, 10, 1), date_to=date(2026, 10, 31))
    reference = brute_force(fares, ROUND_TRIP, **window)

    top = search(fares, JourneyQuery.from_stops(["ICN", "KIX", "ICN"], limit=3, **window))

    assert len(top.journeys) == 3
    assert [journey.total_amount for journey in top.journeys] == [
        total for total, _, _ in reference[:3]
    ]


@pytest.mark.parametrize("sort,key", [
    ("price", lambda journey: journey.total_amount),
    ("depart_date", lambda journey: journey.depart_date),
    ("duration", lambda journey: journey.duration_days),
])
def test_sort_reorders_the_same_cheapest_page(fares, sort, key):
    window = dict(date_from=date(2026, 10, 1), date_to=date(2026, 10, 31), limit=10)
    by_price = search(fares, JourneyQuery.from_stops(["ICN", "KIX", "ICN"], **window))
    sorted_page = search(
        fares, JourneyQuery.from_stops(["ICN", "KIX", "ICN"], sort=sort, **window)
    )

    values = [key(journey) for journey in sorted_page.journeys]
    assert values == sorted(values)
    assert sorted(journey.dates for journey in sorted_page.journeys) == sorted(
        journey.dates for journey in by_price.journeys
    )


# ---------------------------------------------------------------------------
# 가격 달력과 요약
# ---------------------------------------------------------------------------


def test_price_calendar_is_the_cheapest_total_per_departure_date(fares):
    window = dict(date_from=date(2026, 10, 1), date_to=date(2026, 10, 31))
    result = search(fares, JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], limit=1, **window,
    ))
    reference = brute_force(fares, ROUND_TRIP, **window)

    cheapest_by_day: dict[date, int] = {}
    for total, dates, _ in reference:
        day = dates[0]
        cheapest_by_day[day] = min(total, cheapest_by_day.get(day, total))

    assert {day.depart_date: day.total_amount for day in result.price_calendar} == (
        cheapest_by_day
    )
    assert [day.depart_date for day in result.price_calendar] == sorted(cheapest_by_day)
    # 달력은 limit과 무관하게 후보 날짜 전체를 덮는다.
    assert len(result.journeys) == 1 and len(result.price_calendar) > 1


def test_cheapest_by_carrier_lists_one_journey_per_carrier(fares):
    window = dict(date_from=date(2026, 10, 1), date_to=date(2026, 10, 31))
    result = search(fares, JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], limit=5, **window,
    ))

    carriers = [journey.carrier for journey in result.cheapest_by_carrier]
    assert sorted(carriers) == ["LJ", "TW"]
    totals = [journey.total_amount for journey in result.cheapest_by_carrier]
    assert totals == sorted(totals)
    for journey in result.cheapest_by_carrier:
        reference = brute_force(fares, ROUND_TRIP, **window)
        best = min(total for total, _, carrier in reference if carrier == journey.carrier)
        assert journey.total_amount == best


# ---------------------------------------------------------------------------
# 데이터가 없을 때
# ---------------------------------------------------------------------------


def test_leg_without_any_price_is_reported_not_raised(fares):
    result = search(fares, JourneyQuery.from_stops(
        ["ICN", "KIX", "NRT"], date_from="2026-10-01", date_to="2026-10-31",
    ))

    assert result.journeys == ()
    assert result.cheapest is None
    assert result.n_combinations == 0
    assert all("KIX->NRT" in line for line in result.unavailable)
    assert result.unavailable


def test_impossible_stay_bounds_are_reported(fares):
    result = search(fares, JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], date_from="2026-10-01", date_to="2026-10-05",
        min_nights=30,
    ))

    assert result.journeys == ()
    assert result.n_combinations == 0
    assert any("날짜 제약" in line for line in result.unavailable)


def test_date_window_outside_collected_range_finds_nothing(fares):
    result = search(fares, JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], date_from="2028-01-01", date_to="2028-01-31",
    ))
    assert result.journeys == ()
    assert result.n_carriers == 0


# ---------------------------------------------------------------------------
# 질의 검증
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("build,message", [
    (lambda: JourneyQuery.from_stops(["ICN"]), "2개 이상"),
    (lambda: JourneyQuery.from_stops(["ICN", "ICN"]), "출발지와 도착지가 같다"),
    (lambda: JourneyQuery.from_stops(["IC", "KIX"]), "IATA"),
    (lambda: JourneyQuery(legs=(LegQuery("ICN", "KIX"), LegQuery("NRT", "ICN"))),
     "이어지지 않는다"),
    (lambda: JourneyQuery.from_stops(["ICN", "KIX"], sort="cheap"), "sort="),
    (lambda: JourneyQuery.from_stops(["ICN", "KIX"], limit=0), "limit"),
    (lambda: JourneyQuery.from_stops(["ICN", "KIX"], price_kinds=("guess",)),
     "price_kinds"),
    (lambda: JourneyQuery.from_stops(["ICN", "KIX"], currency="WONS"), "currency="),
    (lambda: JourneyQuery.from_stops(["ICN", "KIX"], max_total=0), "max_total"),
    (lambda: JourneyQuery.from_stops(["ICN", "KIX"], min_nights=-1), "min_nights"),
    (lambda: JourneyQuery.from_stops(["ICN", "KIX"], min_nights=5, max_nights=2),
     "max_nights"),
    (lambda: JourneyQuery.from_stops(
        ["ICN", "KIX"], date_from="2026-10-05", date_to="2026-10-01"), "date_from"),
])
def test_query_errors_are_explicit(build, message):
    with pytest.raises(QueryError) as error:
        build()
    assert message in str(error.value)


def test_stops_are_normalized_and_round_trip_is_recognized():
    query = JourneyQuery.from_stops([" icn ", "kix", "icn"])
    assert query.stops == ("ICN", "KIX", "ICN")
    assert query.is_round_trip
    assert query.directions() == (("ICN", "KIX"), ("KIX", "ICN"))
    assert not JourneyQuery.from_stops(["ICN", "KIX", "CJJ"]).is_round_trip


def test_date_bounds_stay_open_when_one_leg_window_is_open():
    query = JourneyQuery(legs=(
        LegQuery("ICN", "KIX", date_from=date(2026, 10, 1), date_to=date(2026, 10, 31)),
        LegQuery("KIX", "ICN"),
    ))
    assert query.date_bounds() == (None, None)


# ---------------------------------------------------------------------------
# DB 읽기
# ---------------------------------------------------------------------------


@pytest.fixture
def stored(tmp_path):
    """실응답을 임시 DB에 실제 수집 순서대로 넣는다. data/는 건드리지 않는다."""
    conn = db.connect(tmp_path / "itinerary.db")
    db.upsert_airports(conn, [{"iata": code} for code in ("ICN", "KIX", "CJJ")])
    for capture, adapter_type in CAPTURES:
        adapter = adapter_type(profile_dir=None)
        capture_id = db.insert_raw_capture(conn, "saved-real-response", capture)
        db.insert_price_obs(conn, capture_id, capture.captured_at,
                            adapter.parser_version, adapter.parse(capture))
    yield conn
    conn.close()


def test_load_fares_reads_only_the_requested_directions_and_window(stored):
    query = JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], date_from="2026-10-01", date_to="2026-10-31",
    )
    loaded = itinerary.load_fares(stored, query)

    assert loaded
    assert {(fare.origin, fare.destination) for fare in loaded} == {
        ("ICN", "KIX"), ("KIX", "ICN"),
    }
    assert all(date(2026, 10, 1) <= fare.travel_date <= date(2026, 10, 31)
               for fare in loaded)
    assert all(fare.amount > 0 and fare.source == "collected" for fare in loaded)
    assert all(fare.obs_id and fare.observed_at for fare in loaded)


def test_load_fares_includes_manual_overrides_only_when_asked(stored):
    db.add_fare_override(
        stored, source="뉴스레터 테스트", carrier="LJ", origin="ICN",
        destination="KIX", travel_date="2026-10-06", trip_type="OW",
        point_of_sale="KOR", currency="KRW", amount=59_000,
    )
    stops = ["ICN", "KIX", "ICN"]
    window = dict(date_from="2026-10-01", date_to="2026-10-31")

    with_manual = itinerary.load_fares(
        stored, JourneyQuery.from_stops(stops, **window))
    without_manual = itinerary.load_fares(
        stored, JourneyQuery.from_stops(stops, price_kinds=("calendar",), **window))

    manual = [fare for fare in with_manual if fare.source == "manual"]
    assert [(fare.amount, fare.price_kind, fare.override_id) for fare in manual] == [
        (59_000, "manual", 1)
    ]
    assert all(fare.source == "collected" for fare in without_manual)


def test_manual_override_is_used_when_it_is_the_cheapest_candidate(stored):
    query = JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], date_from="2026-10-01", date_to="2026-10-31", limit=1,
    )
    before = itinerary.search_db(stored, query).cheapest.total_amount
    db.add_fare_override(
        stored, source="뉴스레터 테스트", carrier="LJ", origin="ICN",
        destination="KIX", travel_date="2026-10-06", trip_type="OW",
        point_of_sale="KOR", currency="KRW", amount=1_000,
    )

    cheapest = itinerary.search_db(stored, query).cheapest

    assert cheapest.total_amount < before
    assert cheapest.fares[0].source == "manual"
    assert cheapest.fares[0].travel_date == date(2026, 10, 6)


def test_search_db_matches_search_on_the_same_rows(stored, fares):
    query = JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], date_from="2026-10-01", date_to="2026-10-31", limit=5,
    )
    from_db = itinerary.search_db(stored, query)
    from_fixtures = search(fares, query)

    assert [(journey.carrier, journey.total_amount, journey.dates)
            for journey in from_db.journeys] == [
        (journey.carrier, journey.total_amount, journey.dates)
        for journey in from_fixtures.journeys
    ]
    assert from_db.n_combinations == from_fixtures.n_combinations


def test_reparsed_rows_do_not_duplicate_candidates(stored):
    """price_obs는 append-only다. 재파싱분까지 읽으면 같은 날짜가 두 번 후보가 된다."""
    query = JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], date_from="2026-10-01", date_to="2026-10-31",
    )
    before = itinerary.load_fares(stored, query)
    for row in stored.execute("SELECT capture_id, carrier FROM raw_capture"):
        capture = db.load_capture(stored, row["capture_id"])
        adapter_type = JinAirAdapter if row["carrier"] == "LJ" else TrinityAirwaysAdapter
        adapter = adapter_type(profile_dir=None)
        db.insert_price_obs(stored, capture.capture_id, capture.captured_at,
                            adapter.parser_version, adapter.parse(capture))

    after = itinerary.load_fares(stored, query)
    assert stored.execute("SELECT count(*) FROM price_obs").fetchone()[0] > len(after)
    assert len(after) == len(before)


# ---------------------------------------------------------------------------
# 경유지 중복선택: 구간 위치 하나에 후보 공항이 여러 개
# ---------------------------------------------------------------------------


def test_expand_stops_builds_cartesian_product_excluding_adjacent_duplicates():
    paths = itinerary.expand_stops([["ICN"], ["KIX", "CJJ"], ["ICN"]])
    assert paths == [("ICN", "KIX", "ICN"), ("ICN", "CJJ", "ICN")]


def test_expand_stops_drops_combinations_where_adjacent_airports_match():
    # 두 번째 위치가 KIX 하나뿐이라, 첫 위치가 KIX인 조합은 그 구간이 출발지와
    # 도착지가 같아져 성립하지 않으므로 조용히 빠진다.
    paths = itinerary.expand_stops([["ICN", "KIX"], ["KIX"]])
    assert paths == [("ICN", "KIX")]


def test_expand_stops_rejects_when_no_path_survives():
    with pytest.raises(QueryError, match="출발지와 도착지가 같다"):
        itinerary.expand_stops([["ICN"], ["ICN"]])


def test_expand_stops_requires_two_or_more_positions():
    with pytest.raises(QueryError, match="2개 이상"):
        itinerary.expand_stops([["ICN"]])


def test_expand_stops_normalizes_and_deduplicates_within_a_position():
    paths = itinerary.expand_stops([[" icn ", "ICN"], ["kix"]])
    assert paths == [("ICN", "KIX")]


def test_merge_searches_combines_concrete_paths_by_price(fares):
    # 출발/도착 둘 다 ICN 또는 CJJ를 허용한다. 인접 중복은 없으니 4개 구체 경로가
    # 나오고, TW만 CJJ 구간이 있어 경로별로 후보 항공사가 달라진다.
    paths = itinerary.expand_stops([["ICN", "CJJ"], ["KIX"], ["ICN", "CJJ"]])
    assert len(paths) == 4
    queries = [
        JourneyQuery.from_stops(
            path, date_from="2026-10-01", date_to="2026-10-31", limit=50
        )
        for path in paths
    ]
    results = [search(fares, query) for query in queries]
    assert any(result.journeys for result in results)

    merged = itinerary.merge_searches(results, sort="price", limit=10)

    everyone = sorted(
        (journey for result in results for journey in result.journeys),
        key=lambda journey: (journey.total_amount, journey.dates),
    )[:10]
    assert [(j.carrier, j.total_amount, j.stops) for j in merged.journeys] == [
        (j.carrier, j.total_amount, j.stops) for j in everyone
    ]
    assert merged.n_combinations == sum(result.n_combinations for result in results)
    assert merged.carriers == frozenset().union(*(r.carriers for r in results))
    assert merged.n_carriers == len(merged.carriers)
    # LJ는 CJJ 구간이 없는 경로에서만 나타나지만, 병합 결과는 그 경로까지 본다.
    assert "LJ" in merged.carriers


def test_merge_searches_keeps_the_cheapest_per_carrier_across_paths(fares):
    paths = itinerary.expand_stops([["ICN", "CJJ"], ["KIX"], ["ICN", "CJJ"]])
    queries = [
        JourneyQuery.from_stops(
            path, date_from="2026-10-01", date_to="2026-10-31", limit=50
        )
        for path in paths
    ]
    results = [search(fares, query) for query in queries]
    merged = itinerary.merge_searches(results, sort="price", limit=50)

    for journey in merged.cheapest_by_carrier:
        cheapest_seen = min(
            (j.total_amount for r in results for j in r.journeys if j.carrier == journey.carrier),
            default=None,
        )
        assert cheapest_seen == journey.total_amount


def test_merge_searches_rejects_empty_input():
    with pytest.raises(QueryError):
        itinerary.merge_searches([], sort="price", limit=10)


def test_window_helper_counts_days_not_rows(fares):
    """체류일 계산은 날짜 차이다. 달이 바뀌어도 같은 규칙이다."""
    query = JourneyQuery.from_stops(
        ["ICN", "KIX", "ICN"], date_from="2026-10-28", date_to="2026-11-05",
        min_nights=7, max_nights=7, limit=20,
    )
    result = search(fares, query)

    assert result.journeys
    for journey in result.journeys:
        assert journey.nights == (7,)
        assert journey.dates[1] - journey.dates[0] == timedelta(days=7)


# ---------------------------------------------------------------------------
# 레전드 동선: 필수 방문 + 후보 부분집합/순열 + 같은 국가 가상 이동
# ---------------------------------------------------------------------------


def test_legend_paths_require_all_mandatory_visits_and_mix_every_order():
    countries = {
        "ICN": "KR", "PUS": "KR", "KIX": "JP", "ISG": "JP", "KMI": "JP",
    }
    paths = itinerary.expand_legend_paths(
        ["ICN"], ["ISG"], ["KIX", "KMI"], ["PUS"], countries, max_visits=3,
    )
    visits = {path.visits for path in paths}

    assert ("ISG",) in visits
    assert ("KIX", "ISG") in visits
    assert ("ISG", "KIX") in visits
    assert ("KMI", "ISG", "KIX") in visits
    assert ("KIX",) not in visits
    assert all("ISG" in path.visits for path in paths)


def test_legend_paths_without_required_visit_choose_nonempty_candidate_subsets():
    countries = {"ICN": "KR", "PUS": "KR", "KIX": "JP", "ISG": "JP"}
    paths = itinerary.expand_legend_paths(
        ["ICN"], [], ["KIX", "ISG"], ["PUS"], countries, max_visits=2,
    )
    visits = {path.visits for path in paths}

    assert () not in visits
    assert ("KIX",) in visits
    assert ("ISG",) in visits
    assert ("KIX", "ISG") in visits
    assert ("ISG", "KIX") in visits


def test_legend_paths_allow_only_first_and_last_visit_to_repeat():
    countries = {"ICN": "KR", "PUS": "KR", "KIX": "JP", "ISG": "JP"}
    paths = itinerary.expand_legend_paths(
        ["ICN"], ["ISG"], ["KIX"], ["PUS"], countries, max_visits=2,
    )
    closed = next(path for path in paths if path.visits == ("KIX", "ISG", "KIX"))

    assert closed.returns_to_first_visit
    assert closed.unique_visit_count == 2
    assert [step.mode for step in closed.steps] == ["flight", "ground", "ground", "flight"]
    for path in paths:
        repeated = [code for code in set(path.visits) if path.visits.count(code) > 1]
        assert not repeated or (
            len(repeated) == 1
            and repeated[0] == path.visits[0]
            and path.visits[0] == path.visits[-1]
        )


def test_legend_cross_country_middle_step_requires_a_flight():
    countries = {"ICN": "KR", "KIX": "JP", "CJJ": "KR", "PUS": "KR"}
    path = next(
        path for path in itinerary.expand_legend_paths(
            ["ICN"], ["KIX", "CJJ"], [], ["PUS"], countries, max_visits=2,
        )
        if path.visits == ("KIX", "CJJ")
    )

    assert [(step.origin, step.destination, step.mode) for step in path.steps] == [
        ("ICN", "KIX", "flight"),
        ("KIX", "CJJ", "flight"),
        ("CJJ", "PUS", "flight"),
    ]


def test_legend_query_keeps_disconnected_flight_legs_around_ground_travel():
    countries = {"ICN": "KR", "PUS": "KR", "KIX": "JP", "ISG": "JP"}
    path = next(
        path for path in itinerary.expand_legend_paths(
            ["ICN"], ["KIX", "ISG"], [], ["PUS"], countries, max_visits=2,
        )
        if path.visits == ("KIX", "ISG")
    )
    query = itinerary.legend_flight_query(path, min_nights=2, max_nights=8)

    assert [(leg.origin, leg.destination) for leg in query.legs] == [
        ("ICN", "KIX"), ("ISG", "PUS"),
    ]
    assert query.legs[1].min_nights_before == 2
    assert query.legs[1].max_nights_before == 8


def test_legend_paths_reject_too_small_limit_and_unknown_country():
    countries = {"ICN": "KR", "KIX": "JP"}
    with pytest.raises(QueryError, match="필수 방문지 수"):
        itinerary.expand_legend_paths(
            ["ICN"], ["KIX", "NRT"], [], ["ICN"],
            {**countries, "NRT": "JP"}, max_visits=1,
        )
    with pytest.raises(QueryError, match="국가 정보"):
        itinerary.expand_legend_paths(
            ["ICN"], ["KIX"], [], ["ICN"], {"ICN": "KR"}, max_visits=1,
        )
    with pytest.raises(QueryError, match="하나 이상"):
        itinerary.expand_legend_paths(
            ["ICN"], [], [], ["ICN"], {"ICN": "KR"}, max_visits=1,
        )


# ---------------------------------------------------------------------------
# 다구간(들어가는 도시 != 나오는 도시)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def open_jaw_fares(fares) -> list[itinerary.Fare]:
    """기존 후보에 트리니티 CJJ↔FUK, PUS↔CTS 실응답을 더해 일본 도시를 셋으로 만든다."""
    rows = list(fares)
    for name, origin, destination, start, end in (
        ("trinity_cjjfuk_rt_20260913.json", "CJJ", "FUK", "2026-09-13", "2027-03-28"),
        ("trinity_puscts_rt_20261220_saleend.json", "PUS", "CTS", "2026-12-20", "2027-10-31"),
    ):
        capture = replace(_trinity_capture(name, origin, destination),
                          req_date_from=start, req_date_to=end)
        for obs in TrinityAirwaysAdapter(profile_dir=None).parse(capture):
            if obs.amount is not None:
                rows.append(itinerary.Fare(
                    carrier=obs.carrier, origin=obs.origin, destination=obs.destination,
                    travel_date=obs.travel_date, amount=obs.amount,
                    trip_type=obs.trip_type, obs_id=len(rows) + 1,
                ))
    return rows


HOMES, CITIES = ("ICN", "CJJ", "PUS"), ("KIX", "FUK", "CTS")


@pytest.mark.parametrize("options", [
    {},
    {"include": ("FUK",)},
    {"weekend_only": True, "max_nights": 2},
    {"touch": date(2027, 1, 15)},
    # 도시 짝마다 다른 이동 비용. 없는 짝(KIX-CTS)은 갈 수 없는 곳이라 빠져야 한다.
    {"ground": {("KIX", "FUK"): 126_300, ("FUK", "KIX"): 126_300,
                ("FUK", "CTS"): 5_000, ("CTS", "FUK"): 5_000}},
    {"ground": {("KIX", "CTS"): 0, ("CTS", "KIX"): 0, ("KIX", "FUK"): 90_000,
                ("FUK", "KIX"): 90_000}, "include": ("KIX",)},
    # 같은 도시 짝을 주면 왕복도 함께 나온다.
    {"ground": {("KIX", "KIX"): 0, ("CTS", "CTS"): 0, ("KIX", "FUK"): 5_000},
     "include": ("KIX", "CTS")},
])
def test_open_jaw_matches_brute_force(open_jaw_fares, options):
    given = {"min_nights": 1, "max_nights": 5, **options}
    found, pairs = itinerary.lowest_open_jaw(open_jaw_fares, HOMES, CITIES, **given)

    touch, include, ground = given.get("touch"), given.get("include"), given.get("ground")
    backs: dict[tuple[str, date], list] = {}
    for fare in open_jaw_fares:
        if fare.origin in CITIES:
            backs.setdefault((fare.carrier, fare.travel_date), []).append(fare)
    by_route: dict[tuple, int] = {}
    by_days: dict[tuple, int] = {}
    for out in open_jaw_fares:
        if out.destination not in CITIES:
            continue
        for n in range(given["min_nights"], given["max_nights"] + 1):
            day, back_day = out.travel_date, out.travel_date + timedelta(days=n)
            if given.get("weekend_only") and not itinerary.is_weekend_trip(day, back_day):
                continue
            if touch and touch not in (day, back_day):
                continue
            for back in backs.get((out.carrier, back_day), ()):
                visits = (out.destination, back.origin)
                if include and not set(include) & set(visits):
                    continue
                if visits[0] == visits[1] if ground is None else visits not in ground:
                    continue
                total = out.amount + back.amount
                key = (visits, day, back_day if touch else None)
                by_route[key] = min(total, by_route.get(key, total))
                total += ground[visits] if ground else 0   # 달력 총액에만 이동 비용이 든다
                by_days[day, back_day] = min(total, by_days.get((day, back_day), total))

    assert by_route
    assert {
        (visits, low.air_journey.depart_date, low.air_journey.last_date if touch else None):
            low.air_journey.total_amount
        for visits, lows in found.items() for low in lows
    } == by_route
    assert {days: total for days, (total, _) in pairs.items()} == by_days
    for visits, lows in found.items():
        for low in lows:
            out, back = low.air_journey.fares
            assert out.carrier == back.carrier
            assert (out.destination, back.origin) == visits
            assert low.path.visits == tuple(dict.fromkeys(visits))
            assert low.path.points == (out.origin, *low.path.visits, back.destination)


def test_open_jaw_per_route_keeps_the_cheapest_or_earliest(open_jaw_fares):
    full, all_pairs = itinerary.lowest_open_jaw(open_jaw_fares, HOMES, CITIES, min_nights=1)
    cheap, pairs = itinerary.lowest_open_jaw(
        open_jaw_fares, HOMES, CITIES, min_nights=1, per_route=3)
    early, _ = itinerary.lowest_open_jaw(
        open_jaw_fares, HOMES, CITIES, min_nights=1, per_route=3, soon=True)
    assert pairs == all_pairs          # 달력은 자르기 전 전체를 본다
    for visits, lows in full.items():
        totals = sorted(low.air_journey.total_amount for low in lows)
        assert sorted(low.air_journey.total_amount for low in cheap[visits]) == totals[:3]
        assert early[visits] == lows[:3]


@pytest.mark.parametrize("options", [
    {}, {"min_nights": 0}, {"weekend_only": True}, {"touch": date(2027, 1, 15)},
    {"outside": True}, {"outside": True, "touch": date(2027, 1, 15)},
])
@pytest.mark.parametrize("ground", [
    {"FUK": (0, 0), "KIX": (20_000, 150), "CTS": (30_000, 770)},
    {"CTS": (0, 0), "KIX": (15_000, 500), "FUK": (5_000, 770)},
])
def test_detours_match_brute_force(open_jaw_fares, ground, options):
    given = {"min_nights": 1, "max_nights": 5, **options}
    touch = given.get("touch")
    backs: dict[tuple[str, date], list] = {}
    for fare in open_jaw_fares:
        if fare.origin in CITIES:
            backs.setdefault((fare.carrier, fare.travel_date), []).append(fare)
    direct, best = {}, {}
    for out in open_jaw_fares:
        if out.destination not in CITIES:
            continue
        for n in range(given["min_nights"], given["max_nights"] + 1):
            days = (out.travel_date, out.travel_date + timedelta(days=n))
            if given.get("weekend_only") and not itinerary.is_weekend_trip(*days):
                continue
            if touch and touch not in days:
                continue
            for back in backs.get((out.carrier, days[1]), ()):
                rides = (ground[out.destination], ground[back.origin])
                total = out.amount + back.amount + sum(cost for cost, _ in rides)
                minutes = sum(m for _, m in rides)
                if minutes == 0:
                    direct[days] = min(total, direct.get(days, total))
                elif given.get("outside") and 0 in (rides[0][1], rides[1][1]):
                    continue
                elif minutes <= n * itinerary.DETOUR_MINUTES_PER_NIGHT:
                    best[days] = min(total, best.get(days, total))
    wins = {days: (total, direct[days]) for days, total in best.items()
            if days in direct and direct[days] - total >= itinerary.MIN_DETOUR_SAVING}

    found = itinerary.find_detours(open_jaw_fares, HOMES, ground, **given)
    got = {v.air_journey.dates: (v.estimate, v.direct.total_amount) for v in found}
    assert [v.estimate for v in found] == sorted(v.estimate for v in found)
    if touch:
        assert got == wins
        return
    # 날짜가 자유로우면 평소 직행보다 싼 것만, 드나드는 곳마다 가장 싼 1건.
    typical = sorted(direct.values())[len(direct) // 2]
    kept = {days: pair for days, pair in wins.items() if pair[0] <= typical}
    assert got.items() <= kept.items() and bool(got) == bool(kept)
    if kept:
        assert found[0].estimate == min(total for total, _ in kept.values())
    routes = [(v.air_journey.fares[0].destination, v.air_journey.fares[1].origin) for v in found]
    assert len(routes) == len(set(routes))


def test_detour_cases_are_not_vacuous(open_jaw_fares):
    ground = {"FUK": (0, 0), "KIX": (20_000, 150), "CTS": (30_000, 770)}
    for outside in (False, True):
        assert itinerary.find_detours(
            open_jaw_fares, HOMES, ground, min_nights=1, max_nights=5, outside=outside)
