"""위탁수하물 부담금 추정. 요금표는 ``bag.toml``이고 수집 관측이 아니다.

``n``명이 가방 ``m``개를 맡길 때 한 사람이 나눠 내는 몫을 운임에 얹어, 가방까지
넣은 값으로 최저가를 고르게 한다. ``price_obs``에는 넣지 않고, 화면에서도 항공권과
나눠 보여 준다.
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable
from dataclasses import replace
from functools import cache
from pathlib import Path

from .itinerary import Fare

BAG_TOML = Path(__file__).with_name("bag.toml")
MAX_PEOPLE = 9


@cache
def table() -> dict:
    return tomllib.loads(BAG_TOML.read_text(encoding="utf-8"))


def fee(carrier: str, trip_type: str, fare_class: str | None, krw_per_jpy: float) -> float:
    """이 구간에 가방 1개를 더하는 값(원). 운임에 들어 있으면 0."""
    row = table()["carriers"][carrier]
    included = row.get("included", ())
    if "*" in included or fare_class in included:
        return 0
    currency, amount = row["back" if trip_type == "RT_IN" else "out"]
    return amount * {"KRW": 1, "JPY": krw_per_jpy, "USD": table()["krw_per_usd"]}[currency]


def add_share(fares: Iterable[Fare], people: int, bags: int, krw_per_jpy: float) -> list[Fare]:
    """구간마다 1인당 몫(100원 단위)을 ``amount``에 얹고 ``bag_amount``에 따로 남긴다."""
    shares: dict[tuple, int] = {}
    found = []
    for fare in fares:
        if fare.carrier not in table()["carriers"]:  # 요금을 모르면 견줄 수 없다(수동 입력한 다른 항공사)
            continue
        key = (fare.carrier, fare.trip_type, fare.fare_class)
        if key not in shares:
            shares[key] = round(fee(*key, krw_per_jpy) * bags / people / 100) * 100
        share = shares[key]
        found.append(replace(fare, amount=fare.amount + share, bag_amount=share) if share else fare)
    return found


def notes(carrier_names: dict[str, str]) -> dict:
    """화면 각주용: 항공사별 무게와, 공식 페이지에서 확인하지 못한 항공사."""
    rows = table()["carriers"]
    return {
        "kg": {carrier_names[c]: row["kg"] for c, row in rows.items()},
        "unofficial": [carrier_names[c] for c, row in rows.items() if row.get("unofficial")],
    }
