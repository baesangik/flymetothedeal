"""가고 싶은 곳을 모두 도는 여정 추천. 드나드는 공항과 도는 순서까지 고른다.

항공권은 :mod:`ftd.itinerary`와 같은 관측(``price_obs_on_sale``)을 읽고, 현지 이동비는
``trip.toml``과 ``rail.toml``의 정가표로 어림한다. 이동비는 관측이 아니므로 항공 총액과
섞지 않고 따로 들고 다닌다. 이 모듈은 네트워크에 접근하지 않는다.

비행 시각은 달력 관측에 없다. 후보를 뽑은 뒤 :mod:`ftd.flightcheck`가 확인하고, 시각이
괜찮은지는 여기 :func:`arrival_ok`와 :func:`departure_ok`가 판단한다.
"""

from __future__ import annotations

import tomllib
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta
from functools import cache
from itertools import permutations
from pathlib import Path

from ftd import rail
from ftd.itinerary import Fare, Journey, _better

TRIP_TOML = Path(__file__).with_name("trip.toml")

#: 한 번에 고를 수 있는 곳. 순서를 전부 세므로 하나 늘 때마다 몇 배로 는다.
MAX_PLACES = 6
#: 가까운 길을 고를 때 1분을 몇 엔으로 치는지. rail.toml을 고를 때 쓴 값과 같다.
YEN_PER_MINUTE = 40
#: 1박마다 참고 탈 수 있는 이동 시간(분). 넘으면 여행이 아니라 이동이다.
MINUTES_PER_NIGHT = 240
#: 덤 도시와 괴랄한 동선은 제일 싼 여정보다 이만큼까지만 비싸도 된다(원).
EXTRA_BUDGET = 50_000
#: 편한 여정은 제일 싼 여정의 이 배까지만 본다.
COMFORT_RATIO = 1.3


class TripError(ValueError):
    """요청 자체가 성립하지 않는다(모르는 곳, 너무 많은 곳)."""


@dataclass(frozen=True)
class Hop:
    """현지 이동 한 번."""

    origin: str
    destination: str
    yen: int
    minutes: int
    kind: str


@dataclass(frozen=True)
class Route:
    """들어간 도시에서 갈 곳을 다 돌고 나오는 도시까지."""

    stops: tuple[str, ...]     # 들어간 도시, 도는 곳들, 나오는 도시(겹치면 한 번)
    hops: tuple[Hop, ...]

    @property
    def yen(self) -> int:
        return sum(hop.yen for hop in self.hops)

    @property
    def minutes(self) -> int:
        return sum(hop.minutes for hop in self.hops)

    def won(self, krw_per_jpy: float) -> int:
        return round(self.yen * krw_per_jpy / 100) * 100


@dataclass(frozen=True)
class Plan:
    """추천 후보 1건: 항공권 두 장과 현지 동선."""

    out: Fare
    back: Fare
    route: Route
    ground: int                # 현지 이동비(원, 추정)
    extra: tuple[str, ...]     # 고르지 않았는데 들르게 되는 드나드는 도시

    @property
    def air(self) -> int:
        return self.out.amount + self.back.amount

    @property
    def estimate(self) -> int:
        return self.air + self.ground

    @property
    def nights(self) -> int:
        return (self.back.travel_date - self.out.travel_date).days

    @property
    def shape(self) -> tuple:
        """날짜와 항공사를 뺀 동선. 이것이 같으면 같은 추천으로 본다."""
        return self.out.origin, self.route.stops, self.back.destination

    @property
    def is_plain(self) -> bool:
        """같은 한국 공항에서 같은 일본 도시로 드나드는 보통 왕복인가."""
        return (self.out.origin == self.back.destination
                and rail.city(self.out.destination) == rail.city(self.back.origin))

    @property
    def oddness(self) -> int:
        """보통 왕복에서 얼마나 벗어났는가."""
        return (len(self.extra)
                + (self.out.origin != self.back.destination)
                + (rail.city(self.out.destination) != rail.city(self.back.origin)))

    def journey(self) -> Journey:
        return Journey(self.out.carrier, (self.out, self.back))


@dataclass(frozen=True)
class Pick:
    style: str                 # cheap | easy | bonus | odd
    plan: Plan
    plain: Plan | None         # 같은 날짜의 보통 왕복 최저. 없으면 견주지 않는다
    others: tuple[Plan, ...]   # 같은 동선의 다른 날짜


# ---------------------------------------------------------------------------
# 표
# ---------------------------------------------------------------------------


@cache
def _table() -> dict:
    return tomllib.loads(TRIP_TOML.read_text(encoding="utf-8"))


def places() -> dict[str, list[float]]:
    """고를 수 있는 곳 → [경도, 위도]."""
    return _table()["places"]


def gateways() -> list[str]:
    """이 지역으로 드나드는 데 쓰는 일본 공항."""
    return _table()["gateways"]


@cache
def _paths(today: date) -> dict[tuple[str, str], tuple[Hop, ...]]:
    """모든 두 곳 사이의 가장 나은 길(요금 + 시간값). 갈아타면 이동이 여러 번이다."""
    names = list(places())
    direct: dict[tuple[str, str], Hop] = {}

    def add(a, b, yen, minutes, kind):
        for x, y in ((a, b), (b, a)):
            direct[x, y] = Hop(x, y, yen, minutes, kind)

    codes = {rail.city(code): code for code in gateways()}
    links = rail.links(codes.values(), today)
    for (a, b), link in links.items():
        add(rail.city(a), rail.city(b), link.yen, link.minutes, link.kind)
    for key, (yen, minutes, kind) in _table()["links"].items():
        add(*key.split("-"), yen, minutes, kind)

    def cost(hops):
        return sum(h.yen + YEN_PER_MINUTE * h.minutes for h in hops), len(hops)

    best: dict[tuple[str, str], tuple[Hop, ...]] = {pair: (hop,) for pair, hop in direct.items()}
    best.update({(name, name): () for name in names})
    for k in names:
        for i in names:
            for j in names:
                if (i, k) in best and (k, j) in best:
                    via = best[i, k] + best[k, j]
                    if (i, j) not in best or cost(via) < cost(best[i, j]):
                        best[i, j] = via
    return best


def best_route(start: str, wanted: Collection[str], end: str, today: date) -> Route:
    """``start``에서 ``wanted``를 다 돌고 ``end``에서 끝나는 가장 나은 순서."""
    paths = _paths(today)
    middle = [name for name in wanted if name not in (start, end)]

    def build(order):
        stops = [start, *order]
        if end != stops[-1]:
            stops.append(end)
        hops = tuple(h for a, b in zip(stops, stops[1:]) for h in paths[a, b])
        return Route(tuple(stops), hops)

    return min((build(order) for order in permutations(middle)),
               key=lambda r: (r.yen + YEN_PER_MINUTE * r.minutes, r.stops))


# ---------------------------------------------------------------------------
# 후보와 추천
# ---------------------------------------------------------------------------


def find_plans(
    fares, homes: Collection[str], wanted: Collection[str], *, today: date,
    krw_per_jpy: float, min_nights: int, max_nights: int,
) -> list[Plan]:
    """갈 곳을 다 도는 후보. (한국 공항 둘, 드나드는 도시 둘, 날짜 둘)마다 최저 1건.

    두 항공 구간은 같은 항공사다(달력가가 같은 항공사 왕복 안에서만 유효하다).
    """
    wanted = tuple(dict.fromkeys(wanted))
    unknown = [name for name in wanted if name not in places()]
    if unknown or not wanted:
        raise TripError("모르는 곳: " + ", ".join(unknown) if unknown else "갈 곳을 하나 이상 고르세요.")
    if len(wanted) > MAX_PLACES:
        raise TripError(f"한 번에 {MAX_PLACES}곳까지 고를 수 있습니다.")

    # (항공사, 한국 공항, 도시) → 날짜 → 최저. 같은 도시의 두 공항은 여기서 싼 쪽만 남는다.
    outs: dict[tuple[str, str, str], dict[date, Fare]] = {}
    backs: dict[tuple[str, str, str], dict[date, Fare]] = {}
    gates = set(gateways())
    for fare in fares:
        if fare.origin in homes and fare.destination in gates:
            slot = outs.setdefault((fare.carrier, fare.origin, rail.city(fare.destination)), {})
        elif fare.origin in gates and fare.destination in homes:
            slot = backs.setdefault((fare.carrier, fare.destination, rail.city(fare.origin)), {})
        else:
            continue
        current = slot.get(fare.travel_date)
        if current is None or _better(fare, current):
            slot[fare.travel_date] = fare

    routes: dict[tuple[str, str], Route] = {}
    best: dict[tuple, Plan] = {}
    for (carrier, home, a), firsts in outs.items():
        for (other, last, b), seconds in backs.items():
            if other != carrier:
                continue
            if (a, b) not in routes:
                routes[a, b] = best_route(a, wanted, b, today)
            route = routes[a, b]
            ground = route.won(krw_per_jpy)
            extra = tuple(dict.fromkeys(city for city in (a, b) if city not in wanted))
            # 이동이 길면 그만큼 밤이 있어야 한다.
            fewest = max(min_nights, -(-route.minutes // MINUTES_PER_NIGHT))
            for day, out in firsts.items():
                for n in range(fewest, max_nights + 1):
                    back = seconds.get(day + timedelta(days=n))
                    if back is None:
                        continue
                    key = home, last, a, b, day, n
                    if key not in best or out.amount + back.amount < best[key].air:
                        best[key] = Plan(out, back, route, ground, extra)
    return list(best.values())


def recommend(plans: list[Plan], *, others: int = 3) -> list[Pick]:
    """성격이 다른 여정을 최대 4개 고른다. 같은 동선은 한 번만 나온다."""
    if not plans:
        return []
    ranked = sorted(plans, key=lambda p: (p.estimate, p.route.minutes, p.out.travel_date, p.shape))
    plain: dict[tuple[date, date], Plan] = {}
    by_shape: dict[tuple, list[Plan]] = {}
    for plan in ranked:
        by_shape.setdefault(plan.shape, []).append(plan)
        if plan.is_plain:
            plain.setdefault((plan.out.travel_date, plan.back.travel_date), plan)
    leaders = [group[0] for group in by_shape.values()]   # 동선마다 최저. 이미 싼 순서다
    floor = leaders[0].estimate
    near = [p for p in leaders if p.estimate <= floor + EXTRA_BUDGET]

    picks: list[Pick] = []
    used: set[tuple] = set()

    def add(style: str, choices: list[Plan]) -> None:
        plan = next((p for p in choices if p.shape not in used), None)
        if plan is None:
            return
        used.add(plan.shape)
        same = plain.get((plan.out.travel_date, plan.back.travel_date))
        picks.append(Pick(style, plan, None if same is None or same.shape == plan.shape else same,
                          tuple(by_shape[plan.shape][1:others + 1])))

    add("cheap", leaders)
    # 이동이 짧은 순. 이미 제일 싼 것이 제일 편하기도 하면 따로 내지 않는다.
    easy = sorted((p for p in leaders if p.estimate <= floor * COMFORT_RATIO),
                  key=lambda p: (p.route.minutes, len(p.route.hops), p.estimate))
    if easy[0].route.minutes < leaders[0].route.minutes:
        add("easy", easy[:1])
    add("bonus", [p for p in near if p.extra])
    add("odd", sorted((p for p in near if p.oddness >= 2), key=lambda p: (-p.oddness, p.estimate)))
    return picks


# ---------------------------------------------------------------------------
# 비행 시각
# ---------------------------------------------------------------------------

#: 첫차를 이만큼까지 기다리는 새벽 도착은 괜찮다(분, 2026-12-27 사용자 의견).
WAIT_FIRST_TRAIN = 60
#: 비행기에서 내려 입국하고 역까지 가는 시간, 출발 몇 분 전에 공항에 있어야 하는지(분).
TO_PLATFORM = 60
CHECK_IN = 60
#: 돌아올 때 공항에서 이보다 오래 갇히면 나쁘다(분).
MAX_STUCK = 180


def _minutes(clock: str) -> int:
    hour, minute = clock.split(":")
    return int(hour) * 60 + int(minute)


def _trains(airport: str) -> dict[str, int] | None:
    row = _table()["trains"].get(airport)
    return {key: _minutes(row[key]) for key in ("first_out", "last_out", "first_in", "last_in")} if row else None


def arrival_ok(airport: str, clock: str) -> bool | None:
    """일본 도착 시각이 괜찮은가. 표에 없는 공항이면 None.

    첫차 1시간 전부터 막차를 탈 수 있을 때까지면 괜찮다. 그 사이 한밤 도착이 나쁘다.
    ``last_out``은 자정을 넘기면 24시 이후(예: 24:10)로 적는다.
    """
    trains = _trains(airport)
    if trains is None:
        return None
    at = _minutes(clock)
    if at < trains["first_out"] - WAIT_FIRST_TRAIN:
        at += 24 * 60          # 자정을 넘긴 도착은 전날 막차와 견준다
    return at + TO_PLATFORM <= trains["last_out"]


def departure_ok(airport: str, clock: str) -> bool | None:
    """일본 출발 시각이 괜찮은가. 첫차로 가서 탈 수 있거나 막차로 가서 덜 기다리면 된다."""
    trains = _trains(airport)
    if trains is None:
        return None
    at = _minutes(clock)
    if at >= trains["first_in"] + CHECK_IN:
        return True
    return at + 24 * 60 - trains["last_in"] < MAX_STUCK
