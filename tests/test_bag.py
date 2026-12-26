"""위탁수하물 부담금: 요금표, 1인당 몫, 최저가 API에 얹기. 운임은 저장한 실응답만 쓴다."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ftd import bag
from ftd.web import CARRIER_NAMES

from tests.test_web import two_city_client, web_client  # noqa: F401  (fixture)

RAW = Path(__file__).parent / "fixtures" / "raw"
RATE = 8.2416


def test_every_carrier_is_in_the_fee_table():
    rows = bag.table()["carriers"]
    assert rows.keys() == CARRIER_NAMES.keys()
    for row in rows.values():
        assert row["kg"] >= 15
        assert row.get("included") == ["*"] or {"out", "back"} <= row.keys()


def test_fee_depends_on_fare_class_and_direction():
    assert bag.fee("LJ", "RT_OUT", None, RATE) == 0
    assert bag.fee("TW", "RT_OUT", "SmartFare", RATE) == 0
    assert bag.fee("TW", "RT_OUT", "EventFare", RATE) == 40_000
    assert bag.fee("TW", "RT_OUT", None, RATE) == 40_000  # 종류를 모르면 가방이 없는 것으로 본다
    assert bag.fee("ZE", "RT_IN", "special", RATE) == 4_500 * RATE
    assert bag.fee("ZE", "RT_IN", "discount", RATE) == 0
    assert bag.fee("7C", "RT_IN", None, RATE) == 40 * bag.table()["krw_per_usd"]


def test_airbusan_included_classes_match_the_saved_responses():
    """요금표의 included가 예약 응답이 준 등급별 무료 수하물과 같아야 한다."""
    free = {}
    for path in RAW.glob("airbusan_*_[ro][tw]_*.json"):
        for leg in json.loads(path.read_text(encoding="utf-8")).get("listItineraryFare") or []:
            for row in leg.get("listBaggageAllowance") or []:
                free[row["bookingClass"]] = row["freeBaggageWeightAd"]
    assert free
    row = bag.table()["carriers"]["BX"]
    assert {c for c, kg in free.items() if kg} <= set(row["included"])
    assert not {c for c, kg in free.items() if not kg} & set(row["included"])


ASK = {"origins": "CJJ", "candidates": "KIX", "min_nights": 1, "max_nights": 5}


def _journeys(client, **extra):
    data = client.get("/api/lowest", params=ASK | extra).json()
    return data, [j for d in data["destinations"] for j in d["journeys"]]


def test_without_bags_nothing_changes(two_city_client):  # noqa: F811
    data, rows = _journeys(two_city_client)
    assert data["bag_notes"] is None
    assert not any("bag_amount" in j or "estimate_amount" in j for j in rows)


@pytest.mark.parametrize("people, bags, leg", [(1, 1, 40_000), (2, 1, 20_000), (3, 1, 13_300), (3, 3, 40_000)])
def test_share_is_added_apart_from_the_air_fare(two_city_client, people, bags, leg):  # noqa: F811
    data, rows = _journeys(two_city_client, people=people, bags=bags)
    assert rows and data["bag_notes"]["kg"]["피치항공"] == 20
    for j in rows:
        assert j["bag_amount"] in (0, leg, 2 * leg)  # 이벤트 운임인 구간 수만큼
        assert sum(j["amounts"]) == j["total_amount"]
        assert j["estimate_amount"] == j["total_amount"] + j["bag_amount"]
    assert min(t[2] for t in data["trips"]) == min(j["estimate_amount"] for j in rows)


def test_bags_never_make_a_day_cheaper_and_detours_use_them_too(two_city_client):  # noqa: F811
    plain = {(a, b): t for a, b, t, _ in _journeys(two_city_client)[0]["trips"]}
    packed = {(a, b): t for a, b, t, _ in _journeys(two_city_client, bags=1)[0]["trips"]}
    assert packed.keys() == plain.keys()
    assert all(plain[k] <= packed[k] <= plain[k] + 80_000 for k in plain)

    share = {"people": 9, "bags": 1}  # 몫이 크면 이 응답에서는 직행보다 싼 우회가 남지 않는다
    packed = {(a, b): t for a, b, t, _ in _journeys(two_city_client, **share)[0]["trips"]}
    rows = two_city_client.get("/api/detours", params={
        "origins": "CJJ", "destinations": "KIX", "via": "KIX,FUK",
        "min_nights": 1, "max_nights": 5, **share}).json()["detours"]
    assert rows
    for row in rows:
        assert row["estimate_amount"] == row["total_amount"] + row["bag_amount"] + row["rail"]["amount"]
        assert row["direct_amount"] == packed[row["depart_date"], row["last_date"]]


def test_jinair_already_includes_the_bag(web_client, monkeypatch):  # noqa: F811
    from ftd import web
    saved = (RAW / "fx_jpykrw_20261224.json").read_text(encoding="utf-8")
    monkeypatch.setattr(web, "_fetch_text", lambda url: saved)
    data = web_client.get("/api/lowest", params={"origins": "ICN", "candidates": "KIX", "bags": 1}).json()
    rows = [j for d in data["destinations"] for j in d["journeys"]]
    assert rows and all(j["bag_amount"] == 0 for j in rows)


def test_more_bags_than_people_is_rejected(two_city_client):  # noqa: F811
    for path, extra in (("/api/lowest", {}), ("/api/detours", {"destinations": "KIX", "via": "FUK"})):
        assert two_city_client.get(path, params=ASK | extra | {"people": 1, "bags": 2}).status_code == 422
