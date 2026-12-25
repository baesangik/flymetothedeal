"""일본 도시 사이 철도비 추정. 다구간에서 도시 사이 이동을 채울 때만 쓴다.

요금표는 ``rail.toml``에 있는 정가이고 수집 관측이 아니다. ``price_obs``에 넣지
않고, 화면에서도 항공권 합계와 나눠 "약"으로 보여 준다. 도시 중심역끼리만 다루며
공항에서 시내까지는 넣지 않는다.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from datetime import date
from functools import cache
from itertools import combinations
from pathlib import Path

RAIL_TOML = Path(__file__).with_name("rail.toml")

#: 유럽중앙은행 고시 환율. 키가 필요 없고 평일 하루 한 번 바뀐다.
RATE_URL = "https://api.frankfurter.dev/v1/latest?base=JPY&symbols=KRW"
#: 1엔이 몇 원인지로 볼 수 있는 범위. 벗어나면 응답이 다른 뜻으로 바뀐 것으로 본다.
RATE_RANGE = (4, 20)

KINDS = ("신칸센", "특급", "재래선")


@dataclass(frozen=True)
class Link:
    """도시 사이 이동 1건. 같은 도시의 다른 공항이면 ``yen``이 0이고 ``kind``가 없다."""

    yen: int
    minutes: int
    kind: str | None

    def won(self, krw_per_jpy: float) -> int:
        """100원 단위로 어림한 원화."""
        return round(self.yen * krw_per_jpy / 100) * 100


@dataclass(frozen=True)
class Rate:
    krw_per_jpy: float
    day: str


@cache
def _table() -> dict:
    table = tomllib.loads(RAIL_TOML.read_text(encoding="utf-8"))
    table["city_of"] = {code: city for city, codes in table["cities"].items() for code in codes}
    return table


def fallback_rate() -> Rate:
    """환율을 한 번도 받지 못했을 때 쓰는 값."""
    return Rate(**_table()["fallback_rate"])


def city(code: str) -> str | None:
    """공항이 속한 도시. 철도로 이어지지 않는 곳이면 None."""
    return _table()["city_of"].get(code)


def links(airports, today: date) -> dict[tuple[str, str], Link]:
    """``airports`` 가운데 철도로 갈 수 있는 짝. 없는 짝은 섬이거나 표에 없는 곳이다.

    ``today``에 산다고 보고, 그날까지 시행된 요금 가운데 가장 나중 것을 쓴다.
    """
    table, fares = _table(), {}
    for step in sorted(table["fares"], key=lambda step: step["since"]):
        if step["since"] <= today:
            fares.update(step["pairs"])
    found: dict[tuple[str, str], Link] = {}
    for a, b in combinations(dict.fromkeys(airports), 2):
        x, y = table["city_of"].get(a), table["city_of"].get(b)
        if x is None or y is None:
            continue
        link = Link(0, 0, None) if x == y else Link(*(fares.get(f"{x}-{y}") or fares[f"{y}-{x}"]))
        found[a, b] = found[b, a] = link
    return found


def parse_rate(text: str) -> Rate:
    """환율 API 응답을 읽는다. 모양이나 크기가 이상하면 ValueError를 던진다."""
    try:
        body = json.loads(text)
        value, day, base = body["rates"]["KRW"] / body["amount"], body["date"], body["base"]
    except (KeyError, TypeError, ZeroDivisionError) as exc:
        raise ValueError(f"환율 응답 구조가 다르다: {exc!r}") from exc
    if base != "JPY" or not RATE_RANGE[0] <= value <= RATE_RANGE[1]:
        raise ValueError(f"1 {base} = {value}원: 엔 환율로 볼 수 없다")
    return Rate(value, date.fromisoformat(day).isoformat())
