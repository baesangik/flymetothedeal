"""다구간 여정 조합. 이미 쌓인 가격 관측으로 최저가 동선을 만든다.

이 모듈은 수집하지 않는다. ``price_obs_on_sale``과 ``fare_override_live``에 있는
관측만 읽는다. 조합 규칙(:func:`search`)은 순수함수로 두고 DB 읽기
(:func:`load_fares`)와 분리해서, 규칙은 네트워크도 DB도 없이 검증한다.

규칙은 두 개가 전부다.

1. **다음 구간은 앞 구간보다 먼저 출발할 수 없다.** 지금 가진 축은 날짜뿐이므로
   (편명·출발/도착 시각은 아직 수집하지 않는다) ``다음 구간 출발일 >= 앞 구간
   출발일``로 본다. 체류일 하한/상한은 질의로 조절한다.
2. **한 여정은 한 항공사로만 만든다.** 아직 편도(``OW``) 관측이 없어서 구간
   가격이 전부 왕복 달력의 방향별 구성가격(``RT_OUT``/``RT_IN``)이고, 그 값은
   같은 항공사 왕복 세트 안에서만 유효하다. 편도를 수집하면 이 제약을 푼다.

그래서 총액은 **추정**이다. 실제 결제가는 ``availability``로 다시 확인해야 하며,
구간마다 근거 ``obs_id``를 달아 원본까지 되짚을 수 있게 한다.

정렬은 총액 오름차순이 기본이고, 같은 총액이면 이른 출발일이 앞이다. 총액
1위만 찾는 게 아니라 상위 N개를 순서대로 내야 하므로, 남은 구간의 최소 합
(``best``)을 미리 구해 그 값을 하한으로 쓰는 최선 우선 탐색으로 뽑는다. 하한이
정확한 최소 합이므로 힙에서 꺼낸 순서가 곧 총액 순서다.

구간 위치 하나에 후보 공항이 여러 개일 수 있다(예: 두 번째 구간이 KIX 또는
ITM 모두 괜찮음). :func:`expand_stops`가 그 조합을 실제로 이어지는 구체 경로
(:class:`JourneyQuery`) 여러 개로 펼치고, 경로마다 :func:`search`를 따로 돈 뒤
:func:`merge_searches`가 결과를 하나로 합친다. 경로가 다르면 관측도 다른
구간(다른 origin/destination)이라 후보 자체가 섞이지 않는다.

레전드 동선은 필수 방문지와 후보 방문지의 부분집합·순열을 먼저 만든다. 첫
방문지를 마지막에 한 번 더 두는 닫힌 동선만 중복을 허용하며, 같은 국가의
방문지 사이는 가격과 시간이 없는 가상 국내 이동으로 잇는다. 첫·마지막 구간과
국가가 바뀌는 구간만 위 항공 조합기에 넣는다.
"""

from __future__ import annotations

import heapq
import sqlite3
from bisect import bisect_left, bisect_right
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import combinations, permutations

#: 질의 기본값. 수집이 한국 POS/KRW뿐이라 기본값도 거기에 맞춘다.
DEFAULT_CURRENCY = "KRW"
DEFAULT_POINT_OF_SALE = "KOR"

#: 후보로 받을 가격 종류. ``availability``가 실제 조회가, ``calendar``가 달력
#: 표시가, ``manual``이 뉴스레터 수동 입력(``fare_override``)이다.
PRICE_KINDS = ("availability", "calendar", "manual")
#: 같은 날짜·구간에 여러 종류가 있을 때 금액이 같으면 이 순서로 고른다.
#: 실제 조회가가 달력 표시가보다 믿을 만하다(실측: 달력 78,000 vs 조회 76,500).
_KIND_RANK = {"availability": 0, "manual": 1, "calendar": 2}

#: 결과 정렬 축. 총액 상위 ``limit``개를 뽑은 뒤 그 안에서 다시 정렬한다.
SORTS = ("price", "depart_date", "duration")

DEFAULT_LIMIT = 20
MAX_LIMIT = 200

# 방문 순열은 매우 빠르게 커진다. UI의 최대 방문지 수와 별개로 실제로 펼칠
# 경로 수도 제한해, 실수로 수십만 개 질의 조합을 만드는 것을 막는다.
MAX_LEGEND_VISITS = 8
MAX_LEGEND_PATHS = 10_000

_INF = float("inf")


class QueryError(ValueError):
    """여정 질의 자체가 성립하지 않는다. 데이터가 없는 것과 구분한다."""


def _as_date(value: date | str, label: str) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise QueryError(f"{label}: 날짜 형식이 아니다: {value!r}") from exc


def _iata(value: str, label: str) -> str:
    code = str(value).strip().upper()
    if len(code) != 3 or not code.isascii() or not code.isalpha():
        raise QueryError(f"{label}: 3자리 IATA 코드여야 한다: {value!r}")
    return code


# ---------------------------------------------------------------------------
# 입력: 후보 간선 1개
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Fare:
    """구간 1개에 붙는 가격 관측 1건. 조합의 후보 간선이다.

    ``price_obs``/``fare_override`` 행을 조합에 필요한 만큼만 옮긴 값이다.
    자연키 축(``carrier``/``origin``/``destination``/``travel_date``/
    ``trip_type``/``point_of_sale``/``currency``/``price_kind``)을 그대로 들고
    있어야 서로 다른 가격 계열이 한 후보로 뭉개지지 않는다.
    """

    carrier: str
    origin: str
    destination: str
    travel_date: date
    amount: int
    currency: str = DEFAULT_CURRENCY
    point_of_sale: str = DEFAULT_POINT_OF_SALE
    trip_type: str = "RT_OUT"
    price_kind: str = "calendar"
    source: str = "collected"          # collected | manual
    obs_id: int | None = None          # 근거 price_obs.obs_id
    override_id: int | None = None     # 근거 fare_override.override_id
    observed_at: str | None = None
    fare_class: str | None = None      # 운임 종류를 알려 주는 항공사만(TW, ZE, BX)
    bag_amount: int = 0                # amount에 얹은 1인당 위탁수하물 몫. ftd/bag.py만 채운다

    def __post_init__(self) -> None:
        if isinstance(self.amount, bool) or not isinstance(self.amount, int):
            # amount는 통화 최소 단위 정수다. 실수로 합산하면 경로 합에서
            # 76500.00000001 같은 값이 생겨 최저가 비교가 조용히 어긋난다.
            raise QueryError(f"amount={self.amount!r}: 통화 최소 단위 정수만 받는다")
        if self.amount <= 0:
            raise QueryError(f"amount={self.amount}: 0과 음수는 후보가 아니다")
        object.__setattr__(self, "travel_date", _as_date(self.travel_date, "travel_date"))


# ---------------------------------------------------------------------------
# 입력: 질의
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LegQuery:
    """구간 1개의 조건.

    ``min_nights_before``/``max_nights_before``는 **앞 구간 출발일로부터의 일수**
    다. 첫 구간에는 앞 구간이 없으므로 무시한다. 0은 같은 날 이어 타는 것을
    허용한다는 뜻이다(시각을 수집하지 않으므로 날짜까지만 본다).
    """

    origin: str
    destination: str
    date_from: date | None = None
    date_to: date | None = None
    min_nights_before: int = 0
    max_nights_before: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "origin", _iata(self.origin, "origin"))
        object.__setattr__(self, "destination", _iata(self.destination, "destination"))
        if self.origin == self.destination:
            raise QueryError(f"{self.origin}->{self.destination}: 출발지와 도착지가 같다")
        for name in ("date_from", "date_to"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _as_date(value, name))
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise QueryError(
                f"{self.origin}->{self.destination}: date_from이 date_to보다 늦다"
            )
        if self.min_nights_before < 0:
            raise QueryError("min_nights_before는 0 이상이어야 한다")
        if self.max_nights_before is not None:
            if self.max_nights_before < self.min_nights_before:
                raise QueryError("max_nights_before가 min_nights_before보다 작다")

    @property
    def label(self) -> str:
        return f"{self.origin}->{self.destination}"


@dataclass(frozen=True)
class JourneyQuery:
    """조합할 여정 1개의 조건.

    ``legs``는 타는 순서대로다. 앞 구간의 도착지가 다음 구간의 출발지여야 한다
    (경유 순서를 지어내지 않는다 — 순서를 정하는 건 사람이다).
    """

    legs: tuple[LegQuery, ...]
    carriers: frozenset[str] | None = None
    currency: str = DEFAULT_CURRENCY
    point_of_sale: str = DEFAULT_POINT_OF_SALE
    price_kinds: tuple[str, ...] = PRICE_KINDS
    max_total: int | None = None
    sort: str = "price"
    limit: int = DEFAULT_LIMIT
    # 레전드 동선에서는 같은 국가 안의 가상 이동이 두 항공 구간 사이를 잇는다.
    # 일반 다구간 공개 질의는 항상 False이고, 레전드 조합기만 True로 만든다.
    _allow_ground_gaps: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "legs", tuple(self.legs))
        if not self.legs:
            raise QueryError("구간이 없다")
        for before, after in zip(self.legs, self.legs[1:]):
            if not self._allow_ground_gaps and before.destination != after.origin:
                raise QueryError(
                    f"구간이 이어지지 않는다: {before.label} 다음에 {after.label}"
                )
        if self.carriers is not None:
            codes = frozenset(str(c).strip().upper() for c in self.carriers)
            if not codes:
                raise QueryError("carriers가 빈 집합이다")
            object.__setattr__(self, "carriers", codes)
        if len(self.currency) != 3:
            raise QueryError(f"currency={self.currency!r} (3자리 통화코드)")
        kinds = tuple(self.price_kinds)
        unknown = [k for k in kinds if k not in PRICE_KINDS]
        if not kinds or unknown:
            raise QueryError(f"price_kinds={self.price_kinds!r} (허용: {PRICE_KINDS})")
        object.__setattr__(self, "price_kinds", kinds)
        if self.max_total is not None and self.max_total <= 0:
            raise QueryError("max_total은 양의 정수여야 한다")
        if self.sort not in SORTS:
            raise QueryError(f"sort={self.sort!r} (허용: {SORTS})")
        if not 1 <= self.limit <= MAX_LIMIT:
            raise QueryError(f"limit은 1..{MAX_LIMIT}이어야 한다")

    @classmethod
    def from_stops(cls, stops, *, date_from: date | str | None = None,
                   date_to: date | str | None = None, min_nights: int = 0,
                   max_nights: int | None = None, **kwargs) -> "JourneyQuery":
        """``["ICN", "KIX", "ICN"]`` 같은 경유 순서로 질의를 만든다.

        날짜 창과 체류일 제약은 모든 구간에 같이 적용한다. 구간마다 다른 창을
        주려면 :class:`LegQuery`를 직접 만든다.
        """
        codes = [_iata(code, "stops") for code in stops]
        if len(codes) < 2:
            raise QueryError("stops에는 공항이 2개 이상 있어야 한다")
        legs = tuple(
            LegQuery(
                origin=origin,
                destination=destination,
                date_from=date_from,
                date_to=date_to,
                min_nights_before=min_nights,
                max_nights_before=max_nights,
            )
            for origin, destination in zip(codes, codes[1:])
        )
        return cls(legs=legs, **kwargs)

    @property
    def stops(self) -> tuple[str, ...]:
        return (self.legs[0].origin,) + tuple(leg.destination for leg in self.legs)

    @property
    def is_round_trip(self) -> bool:
        return len(self.legs) == 2 and self.stops[0] == self.stops[-1]

    def directions(self) -> tuple[tuple[str, str], ...]:
        """중복을 뺀 (출발, 도착) 방향. DB에서 읽을 범위를 정할 때 쓴다."""
        seen: list[tuple[str, str]] = []
        for leg in self.legs:
            pair = (leg.origin, leg.destination)
            if pair not in seen:
                seen.append(pair)
        return tuple(seen)

    def date_bounds(self) -> tuple[date | None, date | None]:
        """모든 구간 창을 덮는 하나의 날짜 범위. 한쪽이라도 열려 있으면 None."""
        froms = [leg.date_from for leg in self.legs]
        tos = [leg.date_to for leg in self.legs]
        return (None if None in froms else min(froms),
                None if None in tos else max(tos))


def expand_stops(candidates) -> list[tuple[str, ...]]:
    """구간별 후보 공항 목록을 실제로 이어질 수 있는 구체 경로들로 펼친다.

    ``candidates``는 위치별 후보 코드 리스트다(예: ``[["ICN"], ["KIX", "ITM"],
    ["ICN"]]`` — 두 번째 구간이 KIX 또는 ITM 둘 다 허용한다는 뜻). 같은 위치
    안의 중복은 지우고, 인접한 두 위치가 같은 공항으로 뽑히는 조합은 그 구간의
    출발지와 도착지가 같아 성립하지 않으므로 제외한다. 남는 경로가 하나도 없으면
    (예: 위치가 전부 같은 공항 하나뿐인 경우) 예외로 막는다 — 조용히 빈 결과를
    돌려주면 "후보가 없다"와 "조합이 아예 성립하지 않는다"가 섞인다.
    """
    positions: list[list[str]] = []
    for index, group in enumerate(candidates):
        codes = list(dict.fromkeys(_iata(code, f"stops[{index}]") for code in group))
        if not codes:
            raise QueryError(f"stops[{index}]: 후보 공항이 없다")
        positions.append(codes)
    if len(positions) < 2:
        raise QueryError("stops에는 공항이 2개 이상 있어야 한다")

    paths: list[tuple[str, ...]] = []

    def build(prefix: tuple[str, ...], remaining: list[list[str]]) -> None:
        if not remaining:
            paths.append(prefix)
            return
        for code in remaining[0]:
            if prefix and prefix[-1] == code:
                continue
            build(prefix + (code,), remaining[1:])

    build((), positions)
    if not paths:
        raise QueryError("stops: 인접한 구간에서 출발지와 도착지가 같다")
    return list(dict.fromkeys(paths))


# ---------------------------------------------------------------------------
# 레전드 동선: 필수 방문지 + 선택 방문지의 부분집합/순열
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LegendStep:
    """레전드 동선의 이동 한 구간. ``mode``은 ``flight`` 또는 ``ground``다."""

    origin: str
    destination: str
    mode: str
    country: str | None = None


@dataclass(frozen=True)
class LegendPath:
    """가격을 붙이기 전의 구체적인 레전드 동선 하나."""

    origin: str
    visits: tuple[str, ...]
    destination: str
    countries: tuple[tuple[str, str], ...]

    @property
    def points(self) -> tuple[str, ...]:
        return (self.origin, *self.visits, self.destination)

    @property
    def unique_visit_count(self) -> int:
        return len(set(self.visits))

    @property
    def returns_to_first_visit(self) -> bool:
        return len(self.visits) > 1 and self.visits[0] == self.visits[-1]

    @property
    def steps(self) -> tuple[LegendStep, ...]:
        country = dict(self.countries)
        last_index = len(self.points) - 2
        out: list[LegendStep] = []
        for index, (origin, destination) in enumerate(zip(self.points, self.points[1:])):
            # 첫 구간과 마지막 구간은 같은 국가여도 반드시 항공이다. 방문지끼리는
            # 같은 국가면 아직 교통수단을 모르므로 비용 0의 가상 국내 이동으로 둔다.
            is_edge = index == 0 or index == last_index
            same_country = country[origin] == country[destination]
            mode = "flight" if is_edge or not same_country else "ground"
            out.append(LegendStep(
                origin=origin,
                destination=destination,
                mode=mode,
                country=country[origin] if mode == "ground" else None,
            ))
        return tuple(out)

    @property
    def flight_directions(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            (step.origin, step.destination)
            for step in self.steps if step.mode == "flight"
        )


def expand_legend_paths(
    origins,
    required_visits,
    candidate_visits,
    destinations,
    countries,
    *,
    max_visits: int,
    max_paths: int = MAX_LEGEND_PATHS,
) -> list[LegendPath]:
    """레전드 동선의 방문 부분집합·순열과 출도착 조합을 펼친다.

    필수 방문지는 항상 한 번 들어가고 후보지는 0개 이상 들어간다. 방문 순서는
    모두 섞는다. 방문지 반복은 금지하되, 한붓그리기처럼 첫 방문지를 마지막에
    한 번 더 두고 같은 관문으로 나가는 닫힌 변형만 허용한다.
    """
    groups = {
        "origins": origins,
        "required_visits": required_visits,
        "candidate_visits": candidate_visits,
        "destinations": destinations,
    }
    normalized: dict[str, list[str]] = {}
    for label, values in groups.items():
        normalized[label] = list(dict.fromkeys(_iata(value, label) for value in values))

    if not normalized["origins"]:
        raise QueryError("origins: 출발 공항이 없다")
    if not normalized["destinations"]:
        raise QueryError("destinations: 도착 공항이 없다")
    if not 1 <= max_visits <= MAX_LEGEND_VISITS:
        raise QueryError(f"max_visits는 1..{MAX_LEGEND_VISITS}이어야 한다")

    required = normalized["required_visits"]
    # 양쪽에 있으면 필수 방문지가 우선이다.
    candidates = [
        code for code in normalized["candidate_visits"] if code not in set(required)
    ]
    if not required and not candidates:
        raise QueryError("필수 방문지나 후보 방문지를 하나 이상 선택해야 한다")
    if len(required) > max_visits:
        raise QueryError("max_visits가 필수 방문지 수보다 작다")

    all_codes = list(dict.fromkeys(
        normalized["origins"] + required + candidates + normalized["destinations"]
    ))
    country_map = {str(code).upper(): value for code, value in dict(countries).items()}
    missing = [code for code in all_codes if not country_map.get(code)]
    if missing:
        raise QueryError(
            "국가 정보가 없는 공항은 가상 국내 이동을 판정할 수 없다: "
            + ", ".join(missing)
        )
    country_pairs = tuple((code, country_map[code]) for code in all_codes)

    paths: list[LegendPath] = []
    seen: set[tuple[str, tuple[str, ...], str]] = set()

    def add(origin: str, visits: tuple[str, ...], destination: str) -> None:
        # 처음과 끝은 실제 비행이어야 하므로 같은 공항으로 나는 구간은 기각한다.
        if origin == visits[0] or visits[-1] == destination:
            return
        key = (origin, visits, destination)
        if key in seen:
            return
        seen.add(key)
        paths.append(LegendPath(origin, visits, destination, country_pairs))
        if len(paths) > max_paths:
            raise QueryError(
                f"레전드 동선이 {max_paths:,}개를 넘는다. 후보지나 최대 방문지 수를 줄여라"
            )

    optional_limit = min(len(candidates), max_visits - len(required))
    # 필수가 없으면 후보도 0개인 빈 여행은 제외한다. 필수가 있으면 후보를 하나도
    # 고르지 않은 동선부터 정상 후보다.
    min_optional = 0 if required else 1
    for n_optional in range(min_optional, optional_limit + 1):
        for optional in combinations(candidates, n_optional):
            selected = (*required, *optional)
            for ordered in permutations(selected):
                visit_variants = [ordered]
                if len(ordered) > 1:
                    # 첫 방문지만 마지막에 한 번 재방문한다. 그 밖의 중복은 만들지 않는다.
                    visit_variants.append((*ordered, ordered[0]))
                for visits in visit_variants:
                    for origin in normalized["origins"]:
                        for destination in normalized["destinations"]:
                            add(origin, visits, destination)

    if not paths:
        raise QueryError("첫·마지막 항공 구간이 성립하는 레전드 동선이 없다")
    return paths


def legend_flight_query(
    path: LegendPath,
    *,
    date_from: date | str | None = None,
    date_to: date | str | None = None,
    min_nights: int = 0,
    max_nights: int | None = None,
    **kwargs,
) -> JourneyQuery:
    """가상 국내 이동을 빼고 가격이 필요한 항공 구간만 질의로 만든다."""
    legs = tuple(
        LegQuery(
            origin,
            destination,
            date_from=date_from,
            date_to=date_to,
            min_nights_before=min_nights,
            max_nights_before=max_nights,
        )
        for origin, destination in path.flight_directions
    )
    return JourneyQuery(legs=legs, _allow_ground_gaps=True, **kwargs)


# ---------------------------------------------------------------------------
# 출력
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Journey:
    """조합 결과 1개. 구간별 근거 :class:`Fare`를 그대로 들고 있다."""

    carrier: str
    fares: tuple[Fare, ...]

    @property
    def total_amount(self) -> int:
        return sum(fare.amount for fare in self.fares)

    @property
    def currency(self) -> str:
        return self.fares[0].currency

    @property
    def dates(self) -> tuple[date, ...]:
        return tuple(fare.travel_date for fare in self.fares)

    @property
    def depart_date(self) -> date:
        return self.fares[0].travel_date

    @property
    def last_date(self) -> date:
        return self.fares[-1].travel_date

    @property
    def duration_days(self) -> int:
        """첫 구간 출발일부터 마지막 구간 출발일까지의 일수."""
        return (self.last_date - self.depart_date).days

    @property
    def nights(self) -> tuple[int, ...]:
        """경유지별 체류일. 구간 사이 날짜 차이다."""
        return tuple((b - a).days for a, b in zip(self.dates, self.dates[1:]))

    @property
    def stops(self) -> tuple[str, ...]:
        return (self.fares[0].origin,) + tuple(fare.destination for fare in self.fares)


@dataclass(frozen=True)
class CalendarDay:
    """출발일별 최저 총액. 항공권 사이트의 "가격 달력"에 해당한다."""

    depart_date: date
    total_amount: int
    carrier: str


@dataclass(frozen=True)
class JourneySearch:
    """조합 결과 묶음."""

    query: JourneyQuery
    journeys: tuple[Journey, ...] = ()
    #: 첫 구간 출발일별 최저 총액. 후보 날짜 전체를 덮는다(``limit`` 무관).
    price_calendar: tuple[CalendarDay, ...] = ()
    #: 항공사별 최저 여정 1개. 총액 오름차순.
    cheapest_by_carrier: tuple[Journey, ...] = ()
    #: 조합이 안 된 이유. 항공사·구간별로 사람이 읽을 문장이다.
    unavailable: tuple[str, ...] = ()
    #: 제약을 만족하는 조합의 총 개수. ``limit``으로 잘라도 이 수는 전체다.
    n_combinations: int = 0
    #: 후보가 하나라도 있던 항공사 수.
    n_carriers: int = 0
    #: 후보가 하나라도 있던 항공사 코드. :func:`merge_searches`가 여러 결과를
    #: 합칠 때 ``n_carriers``를 다시 세는 근거로 쓴다.
    carriers: frozenset[str] = frozenset()

    @property
    def cheapest(self) -> Journey | None:
        return self.journeys[0] if self.journeys else None

    @property
    def currency(self) -> str:
        return self.query.currency


@dataclass(frozen=True)
class LegendJourney:
    """가상 국내 이동이 섞인 레전드 동선에 실제 항공 운임을 붙인 결과."""

    path: LegendPath
    air_journey: Journey

    @property
    def carrier(self) -> str:
        return self.air_journey.carrier

    @property
    def total_amount(self) -> int:
        return self.air_journey.total_amount

    @property
    def currency(self) -> str:
        return self.air_journey.currency

    @property
    def depart_date(self) -> date:
        return self.air_journey.depart_date

    @property
    def last_date(self) -> date:
        return self.air_journey.last_date

    @property
    def duration_days(self) -> int:
        return self.air_journey.duration_days


@dataclass(frozen=True)
class LegendSearch:
    """여러 방문 순열에서 나온 레전드 동선 결과 묶음."""

    journeys: tuple[LegendJourney, ...]
    price_calendar: tuple[CalendarDay, ...]
    cheapest_by_carrier: tuple[LegendJourney, ...]
    unavailable: tuple[str, ...]
    n_combinations: int
    n_carriers: int
    n_path_patterns: int

    @property
    def cheapest(self) -> LegendJourney | None:
        return min(
            self.journeys,
            key=lambda value: (
                value.total_amount, value.air_journey.dates, value.path.points
            ),
            default=None,
        )


# ---------------------------------------------------------------------------
# 조합
# ---------------------------------------------------------------------------


def _better(new: Fare, old: Fare) -> bool:
    return (new.amount, _KIND_RANK[new.price_kind]) < (old.amount, _KIND_RANK[old.price_kind])


def _candidates(fares, query: JourneyQuery) -> dict[str, list[dict[date, Fare]]]:
    """항공사별로 ``구간 -> {출발일: 최저 후보}``를 만든다.

    같은 (항공사, 구간, 날짜)에 여러 관측이 있으면 금액이 싼 것, 금액이 같으면
    믿을 만한 종류(:data:`_KIND_RANK`)를 남긴다. 서로 다른 날짜나 다른 항공사를
    한 후보로 합치지는 않는다.
    """
    n = len(query.legs)
    slots: dict[str, list[dict[date, Fare]]] = {}
    for fare in fares:
        if fare.currency != query.currency or fare.point_of_sale != query.point_of_sale:
            continue
        if fare.price_kind not in query.price_kinds:
            continue
        if query.carriers is not None and fare.carrier not in query.carriers:
            continue
        for index, leg in enumerate(query.legs):
            if fare.origin != leg.origin or fare.destination != leg.destination:
                continue
            if leg.date_from and fare.travel_date < leg.date_from:
                continue
            if leg.date_to and fare.travel_date > leg.date_to:
                continue
            by_date = slots.setdefault(fare.carrier, [{} for _ in range(n)])[index]
            current = by_date.get(fare.travel_date)
            if current is None or _better(fare, current):
                by_date[fare.travel_date] = fare
    return slots


def _window(next_dates: list[date], depart: date, leg: LegQuery) -> tuple[int, int]:
    """앞 구간이 ``depart``에 출발했을 때 다음 구간이 쓸 수 있는 날짜 구간.

    ``[lo, hi)``는 ``next_dates``의 인덱스다. 여기가 "도착은 출발보다 빠를 수
    없다"를 강제하는 단 한 곳이다.
    """
    lo = bisect_left(next_dates, depart + timedelta(days=leg.min_nights_before))
    if leg.max_nights_before is None:
        return lo, len(next_dates)
    return lo, bisect_right(next_dates, depart + timedelta(days=leg.max_nights_before))


def _suffix_min(values: list[float]) -> list[float]:
    out = [_INF] * (len(values) + 1)
    for i in range(len(values) - 1, -1, -1):
        out[i] = min(values[i], out[i + 1])
    return out


def _solve(dates: list[list[date]], prices: list[list[int]],
           legs: tuple[LegQuery, ...]) -> tuple[list[list[int | None]], list[list[int]]]:
    """뒤에서부터 "이 구간을 이 날짜에 타면 남은 구간 합이 최소 얼마"를 채운다.

    ``best[i][j]``는 구간 ``i``를 후보 ``j``에 타는 경우 구간 ``i..끝``의 최소
    총액이다. 이을 수 없으면 None이다. ``counts[i][j]``는 그 아래로 가능한 조합
    수다(결과를 잘라도 "총 몇 개"를 정확히 말할 수 있게).
    """
    last = len(dates) - 1
    best: list[list[int | None]] = [[] for _ in dates]
    counts: list[list[int]] = [[] for _ in dates]
    best[last] = list(prices[last])
    counts[last] = [1] * len(dates[last])

    for i in range(last - 1, -1, -1):
        next_dates = dates[i + 1]
        next_best = [_INF if v is None else v for v in best[i + 1]]
        suffix = _suffix_min(next_best)
        prefix_counts = [0]
        for value in counts[i + 1]:
            prefix_counts.append(prefix_counts[-1] + value)
        row_best: list[int | None] = []
        row_counts: list[int] = []
        for j, depart in enumerate(dates[i]):
            lo, hi = _window(next_dates, depart, legs[i + 1])
            if lo >= hi:
                row_best.append(None)
                row_counts.append(0)
                continue
            rest = suffix[lo] if hi == len(next_dates) else min(next_best[lo:hi])
            row_best.append(None if rest == _INF else prices[i][j] + int(rest))
            row_counts.append(prefix_counts[hi] - prefix_counts[lo])
        best[i] = row_best
        counts[i] = row_counts
    return best, counts


def _enumerate(carrier: str, dates: list[list[date]], fares: list[list[Fare]],
               prices: list[list[int]], best: list[list[int | None]],
               legs: tuple[LegQuery, ...], limit: int,
               max_total: int | None) -> list[Journey]:
    """총액 오름차순으로 상위 ``limit``개를 뽑는다.

    힙의 우선순위는 "여기까지 고른 금액 + 남은 구간 최소 합"이다. 뒤쪽이 정확한
    최소값이므로 이 값은 그 상태에서 완성 가능한 총액의 정확한 하한이고, 따라서
    꺼낸 순서가 곧 총액 순서다. 같은 총액이면 날짜가 이른 쪽이 앞이다.
    """
    n = len(dates)
    heap: list[tuple[int, tuple[date, ...], tuple[int, ...]]] = []
    for j, day in enumerate(dates[0]):
        bound = best[0][j]
        if bound is not None:
            heapq.heappush(heap, (bound, (day,), (j,)))

    found: list[Journey] = []
    while heap and len(found) < limit:
        bound, chosen_dates, chosen = heapq.heappop(heap)
        if max_total is not None and bound > max_total:
            break                      # 하한이 이미 넘었다. 뒤는 더 비싸다.
        index = len(chosen) - 1
        if index == n - 1:
            found.append(Journey(carrier, tuple(fares[i][chosen[i]] for i in range(n))))
            continue
        spent = sum(prices[i][chosen[i]] for i in range(index + 1))
        lo, hi = _window(dates[index + 1], dates[index][chosen[index]], legs[index + 1])
        for k in range(lo, hi):
            rest = best[index + 1][k]
            if rest is None:
                continue
            heapq.heappush(
                heap,
                (spent + rest, chosen_dates + (dates[index + 1][k],), chosen + (k,)),
            )
    return found


def _sort_key(sort: str):
    if sort == "depart_date":
        return lambda j: (j.depart_date, j.total_amount, j.dates)
    if sort == "duration":
        return lambda j: (j.duration_days, j.total_amount, j.dates)
    return lambda j: (j.total_amount, j.dates)


def search(fares, query: JourneyQuery) -> JourneySearch:
    """후보 :class:`Fare` 목록에서 여정을 조합한다. 순수함수다.

    항공사별로 따로 푼다. 여정을 한 항공사로만 만드는 제약(모듈 docstring 2번)이
    그대로 탐색 단위가 되므로, 섞인 결과가 나올 경로 자체가 없다.
    """
    slots = _candidates(fares, query)
    unavailable: list[str] = []
    per_carrier: list[list[Journey]] = []
    calendar: dict[date, tuple[int, str]] = {}
    n_combinations = 0

    for carrier in sorted(slots):
        by_leg = slots[carrier]
        missing = [
            leg.label for leg, candidates in zip(query.legs, by_leg) if not candidates
        ]
        if missing:
            unavailable.append(
                f"{carrier}: 후보 가격이 없는 구간 {', '.join(missing)}"
            )
            continue

        dates: list[list[date]] = []
        fare_rows: list[list[Fare]] = []
        prices: list[list[int]] = []
        for candidates in by_leg:
            ordered = sorted(candidates.items())
            dates.append([day for day, _ in ordered])
            fare_rows.append([fare for _, fare in ordered])
            prices.append([fare.amount for _, fare in ordered])

        best, counts = _solve(dates, prices, query.legs)
        total = sum(counts[0])
        if not total:
            unavailable.append(
                f"{carrier}: 날짜 제약(출발 순서·체류일)을 만족하는 조합이 없다"
            )
            continue
        n_combinations += total

        for j, day in enumerate(dates[0]):
            bound = best[0][j]
            if bound is None:
                continue
            if query.max_total is not None and bound > query.max_total:
                continue
            current = calendar.get(day)
            if current is None or (bound, carrier) < current:
                calendar[day] = (bound, carrier)

        journeys = _enumerate(carrier, dates, fare_rows, prices, best, query.legs,
                              query.limit, query.max_total)
        if journeys:
            per_carrier.append(journeys)
        elif query.max_total is not None:
            unavailable.append(f"{carrier}: max_total 이하인 조합이 없다")

    # 항공사별 상위 limit개만 모아도 전체 상위 limit개는 그 안에 있다.
    merged = sorted(
        (journey for journeys in per_carrier for journey in journeys),
        key=_sort_key("price"),
    )[: query.limit]

    return JourneySearch(
        query=query,
        journeys=tuple(sorted(merged, key=_sort_key(query.sort))),
        price_calendar=tuple(
            CalendarDay(day, total, carrier)
            for day, (total, carrier) in sorted(calendar.items())
        ),
        cheapest_by_carrier=tuple(
            sorted((journeys[0] for journeys in per_carrier), key=_sort_key("price"))
        ),
        unavailable=tuple(unavailable),
        n_combinations=n_combinations,
        n_carriers=len(slots),
        carriers=frozenset(slots),
    )


def search_legend(
    fares,
    path_queries,
    *,
    sort: str,
    limit: int,
) -> LegendSearch:
    """``(LegendPath, JourneyQuery)``들을 각각 풀고 전체 상위 결과를 합친다."""
    items = list(path_queries)
    if not items:
        raise QueryError("search_legend: 조합할 동선이 없다")
    if sort not in SORTS:
        raise QueryError(f"sort={sort!r} (허용: {SORTS})")
    if not 1 <= limit <= MAX_LIMIT:
        raise QueryError(f"limit은 1..{MAX_LIMIT}이어야 한다")

    # 같은 국가 안에서 방문 순서만 달라지면 실제 항공 구간은 같을 수 있다.
    # 동일한 항공 질의를 다시 풀지 않고 결과를 경로 표현에만 재사용한다.
    cache: dict[JourneyQuery, JourneySearch] = {}
    results: list[tuple[LegendPath, JourneySearch]] = []
    # 동선마다 전체 운임을 다시 훑지 않도록 구간별로 미리 나눠 둔다.
    # 원래 순서를 지킨 부분 목록이라 search 결과는 전체를 넘길 때와 같다.
    by_od: dict[tuple[str, str], list[int]] = {}
    fares = list(fares)
    for i, fare in enumerate(fares):
        by_od.setdefault((fare.origin, fare.destination), []).append(i)
    for path, query in items:
        result = cache.get(query)
        if result is None:
            indexes = sorted({
                i
                for od in {(leg.origin, leg.destination) for leg in query.legs}
                for i in by_od.get(od, ())
            })
            result = search([fares[i] for i in indexes], query)
            cache[query] = result
        results.append((path, result))

    def display_key(value: LegendJourney):
        journey = value.air_journey
        if sort == "depart_date":
            return (journey.depart_date, journey.total_amount, journey.dates, value.path.points)
        if sort == "duration":
            return (journey.duration_days, journey.total_amount, journey.dates, value.path.points)
        return (journey.total_amount, journey.dates, value.path.points)

    price_key = lambda value: (
        value.total_amount, value.air_journey.dates, value.path.points
    )
    # 각 경로 질의가 이미 limit개를 갖고 있으므로 전체 가격 상위 limit도 이
    # 합집합에 있다. 기존 다구간 조회와 같이 그 상위 묶음 안에서 표시 정렬한다.
    top_by_price = heapq.nsmallest(
        limit,
        (
            LegendJourney(path, journey)
            for path, result in results
            for journey in result.journeys
        ),
        key=price_key,
    )
    merged = sorted(top_by_price, key=display_key)

    by_carrier: dict[str, LegendJourney] = {}
    for path, result in results:
        for journey in result.cheapest_by_carrier:
            value = LegendJourney(path, journey)
            current = by_carrier.get(value.carrier)
            if current is None or price_key(value) < price_key(current):
                by_carrier[value.carrier] = value

    calendar: dict[date, tuple[int, str]] = {}
    for _, result in results:
        for day in result.price_calendar:
            current = calendar.get(day.depart_date)
            candidate = (day.total_amount, day.carrier)
            if current is None or candidate < current:
                calendar[day.depart_date] = candidate

    unavailable: list[str] = []
    seen_unavailable: set[str] = set()
    for path, result in results:
        label = " → ".join(path.points)
        if result.n_carriers == 0:
            directions = ", ".join(
                f"{origin}->{destination}"
                for origin, destination in path.flight_directions
            )
            line = f"{label}: 후보 가격이 있는 항공사가 없다 ({directions})"
            if line not in seen_unavailable:
                seen_unavailable.add(line)
                unavailable.append(line)
        for reason in result.unavailable:
            line = f"{label}: {reason}"
            if line not in seen_unavailable:
                seen_unavailable.add(line)
                unavailable.append(line)

    carriers = {
        carrier for _, result in results for carrier in result.carriers
    }
    return LegendSearch(
        journeys=tuple(merged),
        price_calendar=tuple(
            CalendarDay(day, total, carrier)
            for day, (total, carrier) in sorted(calendar.items())
        ),
        cheapest_by_carrier=tuple(sorted(by_carrier.values(), key=price_key)),
        unavailable=tuple(unavailable),
        n_combinations=sum(result.n_combinations for _, result in results),
        n_carriers=len(carriers),
        n_path_patterns=len(items),
    )


@dataclass(frozen=True)
class DepartureLow:
    """한 방문지로 한 날짜에 떠나는 왕복 중 최저 총액 1개."""

    path: LegendPath
    air_journey: Journey
    # 같은 항공사·동선에서 총액이 똑같은 다른 복귀일(고른 것보다 늦은 날짜).
    same_price_returns: tuple[date, ...] = ()


def is_weekend_trip(depart: date, back: date) -> bool:
    """금·토·일 안에서 떠나고 돌아오는 2박 이하 일정인가."""
    return depart.weekday() >= 4 and back.weekday() >= 4 and (back - depart).days <= 2


def lowest_by_departure(
    fares, path_queries, *, weekend_only: bool = False, touch: date | None = None
) -> tuple[dict[str, list[DepartureLow]], dict[tuple[date, date], tuple[int, str]]]:
    """방문지 1곳 왕복을 방문지·출발일마다 최저 1건으로 줄인다. 순수함수다.

    :func:`search_legend`는 전체 상위 ``limit``개만 주므로 싼 도시 몇 곳이 결과를
    다 채운다. 모든 도시와 날짜를 한눈에 보려면 이쪽을 쓴다. 후보 선택과 같은
    항공사 제약은 :func:`search`와 같다.

    ``touch``를 주면 그날 떠나거나 돌아오는 일정만 남기고, 출발일로 줄이지 않고
    방문지·출발일·복귀일마다 1건씩 준다.

    두 번째 값은 모든 방문지를 통틀어 (출발일, 복귀일)마다 (최저 총액, 방문지)다.
    """
    pairs: dict[tuple[date, date], tuple[int, str]] = {}
    by_od: dict[tuple[str, str], list[Fare]] = {}
    for fare in fares:
        by_od.setdefault((fare.origin, fare.destination), []).append(fare)

    best: dict[tuple, tuple[tuple, DepartureLow]] = {}
    for path, query in path_queries:
        if len(query.legs) != 2:
            raise QueryError("lowest_by_departure: 방문지 1곳 왕복만 다룬다")
        outbound, inbound = query.legs
        visit = outbound.destination
        subset = [
            fare for leg in query.legs
            for fare in by_od.get((leg.origin, leg.destination), ())
        ]
        for carrier, (outs, backs) in _candidates(subset, query).items():
            back_days = sorted(backs)
            for day, out in outs.items():
                lo, hi = _window(back_days, day, inbound)
                days = [
                    d for d in back_days[lo:hi]
                    if (not weekend_only or is_weekend_trip(day, d))
                    and (touch is None or touch in (day, d))
                    and (query.max_total is None
                         or out.amount + backs[d].amount <= query.max_total)
                ]
                if not days:
                    continue
                for d in days:
                    value = (out.amount + backs[d].amount, visit)
                    if (day, d) not in pairs or value < pairs[day, d]:
                        pairs[day, d] = value
                if touch is None:
                    amount = min(backs[d].amount for d in days)
                    groups = [[d for d in days if backs[d].amount == amount]]
                else:
                    groups = [[d] for d in days]
                for same in groups:
                    back = backs[same[0]]
                    key = (visit, day) if touch is None else (visit, day, same[0])
                    rank = (out.amount + back.amount, same[0], carrier, path.points)
                    current = best.get(key)
                    if current is None or rank < current[0]:
                        best[key] = (rank, DepartureLow(
                            path, Journey(carrier, (out, back)), tuple(same[1:])
                        ))

    result: dict[str, list[DepartureLow]] = {}
    for key in sorted(best):
        result.setdefault(key[0], []).append(best[key][1])
    return result, pairs


def lowest_open_jaw(
    fares, homes, cities, *, include: Collection[str] = (), min_nights: int = 0,
    max_nights: int = 14, weekend_only: bool = False, touch: date | None = None,
    soon: bool = False, per_route: int | None = None,
    ground: dict[tuple[str, str], int] | None = None,
) -> tuple[
    dict[tuple[str, str], list[DepartureLow]],
    dict[tuple[date, date], tuple[int, tuple[str, str]]],
]:
    """한 도시로 들어가 다른 도시에서 돌아오는 여정을 도시 짝·출발일마다 줄인다.

    :func:`lowest_by_departure`의 두 도시판이고 순수함수다. 두 항공 구간은 같은
    항공사로만 잇는다. ``ground``는 도시 짝마다의 이동 비용이고, 주면 거기 없는
    짝은 갈 수 없는 것으로 보고 뺀다. ``(도시, 도시)`` 짝도 주면 그 도시 왕복도 함께
    찾는다(주지 않으면 왕복은 뺀다). 이 비용은 추정이라 ``DepartureLow``의 항공
    총액에는 넣지 않고 두 번째 값의 총액에만 더한다. ``fares``는 통화·판매국·기간이 이미 걸러진
    :func:`load_fares` 결과여야 한다.

    ``include``를 주면 그 공항들 중 하나로 들어가거나 나오는 짝만 본다.
    ``per_route``는 짝마다 남길 건수이며 총액순(``soon``이면 출발일순)으로 자른다.
    두 번째 값은 자르기 전 전체에서 (출발일, 복귀일)마다 (최저 총액, 도시 짝)이다.
    """
    homes, cities = set(homes), set(cities)

    def allowed(a: str, b: str) -> bool:
        return (not include or a in include or b in include) and (
            a != b if ground is None else (a, b) in ground)

    # 항공사 -> 도시 -> 날짜 -> 최저 운임. 한국 쪽 공항은 두 구간이 서로 독립이라
    # 여기서 미리 가장 싼 곳 하나로 줄여도 최저 총액이 바뀌지 않는다.
    outs: dict[str, dict[str, dict[date, Fare]]] = {}
    backs: dict[str, dict[str, dict[date, Fare]]] = {}
    for fare in fares:
        if fare.origin in homes and fare.destination in cities:
            slot = outs.setdefault(fare.carrier, {}).setdefault(fare.destination, {})
        elif fare.origin in cities and fare.destination in homes:
            slot = backs.setdefault(fare.carrier, {}).setdefault(fare.origin, {})
        else:
            continue
        current = slot.get(fare.travel_date)
        if current is None or _better(fare, current):
            slot[fare.travel_date] = fare

    # 도시 짝마다 이동 비용이 달라 날마다 싼 도시 하나로 줄일 수 없다. 대신 싼 순서로
    # 훑다가 항공료만으로 이미 진 곳에서 멈춘다(이동 비용은 음수가 아니다).
    ground_cost = (lambda a, b: 0) if ground is None else (lambda a, b: ground[a, b])

    def by_day(by_city):
        days: dict[date, list[tuple[int, str]]] = {}
        for city, slot in by_city.items():
            for day, fare in slot.items():
                days.setdefault(day, []).append((fare.amount, city))
        return {day: sorted(values) for day, values in days.items()}

    pairs: dict[tuple[date, date], tuple[int, tuple[str, str]]] = {}
    best: dict[tuple[str, str], dict[tuple, tuple]] = {}
    for carrier in sorted(outs.keys() & backs.keys()):
        out_by, back_by = outs[carrier], backs[carrier]
        back_days = sorted({day for slot in back_by.values() for day in slot})
        returns: dict[date, list[date]] = {}
        for day in {day for slot in out_by.values() for day in slot}:
            lo = bisect_left(back_days, day + timedelta(days=min_nights))
            hi = bisect_right(back_days, day + timedelta(days=max_nights))
            returns[day] = [
                d for d in back_days[lo:hi]
                if (not weekend_only or is_weekend_trip(day, d))
                and (touch is None or touch in (day, d))
            ]

        cheap_back = by_day(back_by)
        for day, firsts in by_day(out_by).items():
            for d in returns[day]:
                seconds, low = cheap_back[d], pairs.get((day, d))
                for amount_a, a in firsts:
                    if low and amount_a + seconds[0][0] > low[0]:
                        break
                    for amount_b, b in seconds:
                        if low and amount_a + amount_b > low[0]:
                            break
                        if allowed(a, b):
                            value = (amount_a + amount_b + ground_cost(a, b), (a, b))
                            if low is None or value < low:
                                low = value
                if low:
                    pairs[day, d] = low

        for b, slot in back_by.items():
            # 복귀일 선택은 들어간 도시와 무관하므로 출발일마다 한 번만 고른다.
            choices: dict[date, list[list[date]]] = {}
            for day, days in returns.items():
                days = [d for d in days if d in slot]
                if not days:
                    continue
                if touch is None:
                    amount = min(slot[d].amount for d in days)
                    choices[day] = [[d for d in days if slot[d].amount == amount]]
                else:
                    choices[day] = [[d] for d in days]
            for a, firsts in out_by.items():
                if not allowed(a, b):
                    continue
                kept = best.setdefault((a, b), {})
                for day, out in firsts.items():
                    for same in choices.get(day, ()):
                        back = slot[same[0]]
                        key = day if touch is None else (day, same[0])
                        rank = (out.amount + back.amount, same[0], carrier)
                        current = kept.get(key)
                        if current is None or rank < current[0]:
                            kept[key] = (rank, out, back, same[1:])

    result: dict[tuple[str, str], list[DepartureLow]] = {}
    for (a, b), kept in sorted(best.items()):
        rows = list(kept.values())
        if per_route is not None:
            order = (lambda r: (r[1].travel_date, r[0])) if soon else (
                lambda r: (r[0][0], r[1].travel_date, r[0]))
            rows = heapq.nsmallest(per_route, rows, key=order)
        if rows:
            result[a, b] = [
                DepartureLow(
                    LegendPath(out.origin, (a,) if a == b else (a, b), back.destination, ()),
                    Journey(rank[2], (out, back)),
                    tuple(same),
                )
                for rank, out, back, same in sorted(
                    rows, key=lambda r: (r[1].travel_date, r[2].travel_date))
            ]
    return result, pairs


#: 우회가 이만큼은 싸야 알린다. 공항에서 시내까지 드는 돈을 빼고 견주기 때문이다.
MIN_DETOUR_SAVING = 10_000
#: 우회에서 1박마다 참고 탈 수 있는 철도 시간(분). 당일치기 우회는 저절로 빠진다.
DETOUR_MINUTES_PER_NIGHT = 240


@dataclass(frozen=True)
class Detour:
    """다른 도시로 드나들고 목적지까지는 철도로 가는 편이 더 싼 일정 1건."""

    air_journey: Journey
    ground_amount: int
    ground_minutes: int
    direct: Journey          # 같은 날짜에 목적지로 바로 오가는 최저 왕복

    @property
    def estimate(self) -> int:
        return self.air_journey.total_amount + self.ground_amount

    @property
    def saving(self) -> int:
        return self.direct.total_amount - self.estimate


def find_detours(
    fares, homes, ground: dict[str, tuple[int, int]], *, min_nights: int = 0,
    max_nights: int = 14, weekend_only: bool = False, touch: date | None = None,
    outside: bool = False,
) -> list[Detour]:
    """목적지로 바로 가는 것보다 싼 우회를 예상가가 낮은 순으로 찾는다. 순수함수다.

    ``ground``는 드나들 공항마다 목적지까지의 편도 (비용, 분)이고, 목적지 자신의
    공항은 ``(0, 0)``이다. 들어가는 곳과 나오는 곳은 달라도 되지만 두 항공 구간은
    같은 항공사다. 가는 날과 오는 날이 똑같은 직행 왕복과만 견주므로, 그 날짜에
    직행 가격이 없으면 우회도 내지 않는다.

    ``touch``가 없으면 날짜가 자유로운 것으로 본다. 직행이 유난히 비싼 날의 우회는
    날짜만 옮겨도 지므로, 직행 총액의 중앙값보다 비싼 우회는 버리고 (들어가는 곳,
    나오는 곳)마다 가장 싼 1건만 남긴다. ``touch``가 있으면 그날 떠나거나 돌아오는 날짜
    짝마다 1건씩 준다. ``outside``면 들어가는 곳과 나오는 곳이 모두 목적지 밖인
    우회만 본다(한쪽이 목적지인 것은 :func:`lowest_open_jaw`가 이미 찾는다).
    """
    homes = set(homes)
    outs: dict[str, dict[date, dict[str, Fare]]] = {}
    backs: dict[str, dict[date, dict[str, Fare]]] = {}
    for fare in fares:
        if fare.origin in homes and fare.destination in ground:
            side, via = outs, fare.destination
        elif fare.origin in ground and fare.destination in homes:
            side, via = backs, fare.origin
        else:
            continue
        slot = side.setdefault(fare.carrier, {}).setdefault(fare.travel_date, {})
        if via not in slot or _better(fare, slot[via]):
            slot[via] = fare

    def options(slot: dict[str, Fare]) -> list[tuple[int, int, str, Fare]]:
        """(철도비를 더한 값, 철도 시간, 공항, 운임). 더 비싸면서 오래 걸리는 곳은 뺀다."""
        kept: list[tuple[int, int, str, Fare]] = []
        for row in sorted((fare.amount + ground[via][0], ground[via][1], via, fare)
                          for via, fare in slot.items()
                          if not (outside and ground[via][1] == 0)):
            if not kept or row[1] < kept[-1][1]:
                kept.append(row)
        return kept

    direct: dict[tuple[date, date], tuple[tuple, Journey]] = {}
    best: dict[tuple[date, date], tuple[tuple, Journey, int]] = {}
    for carrier in sorted(outs.keys() & backs.keys()):
        firsts = {day: options(slot) for day, slot in outs[carrier].items()}
        seconds = {day: options(slot) for day, slot in backs[carrier].items()}
        back_days = sorted(seconds)
        for day, ins in firsts.items():
            lo = bisect_left(back_days, day + timedelta(days=min_nights))
            hi = bisect_right(back_days, day + timedelta(days=max_nights))
            for d in back_days[lo:hi]:
                if (weekend_only and not is_weekend_trip(day, d)) or (
                        touch is not None and touch not in (day, d)):
                    continue
                key, most = (day, d), (d - day).days * DETOUR_MINUTES_PER_NIGHT
                for cost_a, min_a, a, out in ins:
                    for cost_b, min_b, b, back in seconds[d]:
                        minutes = min_a + min_b
                        if minutes == 0:
                            continue
                        rank = (cost_a + cost_b, minutes, carrier, a, b)
                        if minutes <= most and (key not in best or rank < best[key][0]):
                            best[key] = (rank, Journey(carrier, (out, back)), minutes)
                near = [[f for via, f in slot.items() if ground[via][1] == 0]
                        for slot in (outs[carrier][day], backs[carrier][d])]
                if all(near):
                    pair = tuple(min(side, key=lambda f: (f.amount, f.origin, f.destination))
                                 for side in near)
                    rank = (pair[0].amount + pair[1].amount, carrier)
                    if key not in direct or rank < direct[key][0]:
                        direct[key] = (rank, Journey(carrier, pair))

    found = [
        Detour(journey, rank[0] - journey.total_amount, minutes, direct[key][1])
        for key, (rank, journey, minutes) in best.items() if key in direct
    ]
    found = [value for value in found if value.saving >= MIN_DETOUR_SAVING]
    found.sort(key=lambda v: (v.estimate, -v.saving, v.air_journey.dates))
    if touch is not None or not found:
        return found
    totals = sorted(rank[0] for rank, _ in direct.values())
    typical, routes = totals[len(totals) // 2], {}
    for value in found:
        if value.estimate <= typical:
            out, back = value.air_journey.fares
            routes.setdefault((out.destination, back.origin), value)
    return list(routes.values())


def merge_searches(results, *, sort: str, limit: int) -> JourneySearch:
    """:func:`expand_stops`가 만든 구체 경로별 결과를 하나로 합친다.

    각 경로는 별개의 :class:`JourneyQuery`로 :func:`search`를 따로 돈 결과다.
    총액 상위 ``limit``개는 경로별 결과에서도 이미 상위 ``limit``개 안에 들어
    있으므로(경로별 질의에도 같은 ``limit``을 썼다는 전제), 합쳐서 다시 자르면
    전체 상위 ``limit``개가 정확히 나온다. 항공사별 최저와 날짜별 최저 달력도
    같은 방식으로 경로 경계 없이 다시 합친다.
    """
    if not results:
        raise QueryError("merge_searches: 합칠 결과가 없다")

    price_key = _sort_key("price")
    merged_journeys = sorted(
        (journey for result in results for journey in result.journeys),
        key=price_key,
    )[:limit]

    cheapest_by_carrier: dict[str, Journey] = {}
    for result in results:
        for journey in result.cheapest_by_carrier:
            current = cheapest_by_carrier.get(journey.carrier)
            if current is None or price_key(journey) < price_key(current):
                cheapest_by_carrier[journey.carrier] = journey

    calendar: dict[date, tuple[int, str]] = {}
    for result in results:
        for day in result.price_calendar:
            current = calendar.get(day.depart_date)
            if current is None or (day.total_amount, day.carrier) < current:
                calendar[day.depart_date] = (day.total_amount, day.carrier)

    unavailable: list[str] = []
    seen: set[str] = set()
    for result in results:
        for line in result.unavailable:
            if line not in seen:
                seen.add(line)
                unavailable.append(line)

    carriers = frozenset(carrier for result in results for carrier in result.carriers)

    return JourneySearch(
        query=results[0].query,
        journeys=tuple(sorted(merged_journeys, key=_sort_key(sort))),
        price_calendar=tuple(
            CalendarDay(day, total, carrier)
            for day, (total, carrier) in sorted(calendar.items())
        ),
        cheapest_by_carrier=tuple(
            sorted(cheapest_by_carrier.values(), key=price_key)
        ),
        unavailable=tuple(unavailable),
        n_combinations=sum(result.n_combinations for result in results),
        n_carriers=len(carriers),
        carriers=carriers,
    )


# ---------------------------------------------------------------------------
# DB 읽기
# ---------------------------------------------------------------------------

_OBS_SQL = """
SELECT obs_id, observed_at, carrier, origin, destination, travel_date,
       trip_type, point_of_sale, currency, price_kind, amount,
       CASE carrier WHEN 'TW' THEN json_extract(extras, '$.fareType')
                    WHEN 'ZE' THEN json_extract(extras, '$.fareCategory')
                    WHEN 'BX' THEN json_extract(extras, '$.cls') END AS fare_class
FROM price_obs_on_sale
WHERE amount IS NOT NULL
  AND currency = ? AND point_of_sale = ?
  AND price_kind IN ({kinds})
  AND ({directions})
  AND (? IS NULL OR travel_date >= ?)
  AND (? IS NULL OR travel_date <= ?)
"""

_OVERRIDE_SQL = """
SELECT override_id, created_at, carrier, origin, destination, travel_date,
       trip_type, point_of_sale, currency, amount
FROM fare_override_live
WHERE amount IS NOT NULL
  AND currency = ? AND point_of_sale = ?
  AND ({directions})
  AND (? IS NULL OR travel_date >= ?)
  AND (? IS NULL OR travel_date <= ?)
"""


def load_fares(conn: sqlite3.Connection, query: JourneyQuery) -> list[Fare]:
    """질의가 실제로 쓰는 방향·기간·통화만 읽는다.

    ``price_obs``는 append-only라서 같은 자연키가 재파싱분까지 쌓인다. 그래서
    ``price_obs_on_sale`` 뷰만 읽는다. 수동 입력은 살아 있는 것만 보는
    ``fare_override_live``에서 온다.
    """
    directions = query.directions()
    where = " OR ".join("(origin = ? AND destination = ?)" for _ in directions)
    pairs = [code for direction in directions for code in direction]
    start, end = query.date_bounds()
    start = start.isoformat() if start else None
    end = end.isoformat() if end else None

    kinds = [k for k in query.price_kinds if k != "manual"]
    rows: list[Fare] = []
    if kinds:
        sql = _OBS_SQL.format(
            kinds=", ".join("?" for _ in kinds), directions=where,
        )
        params = [query.currency, query.point_of_sale, *kinds, *pairs,
                  start, start, end, end]
        for row in conn.execute(sql, params):
            rows.append(Fare(
                carrier=row["carrier"],
                origin=row["origin"],
                destination=row["destination"],
                travel_date=row["travel_date"],
                amount=row["amount"],
                currency=row["currency"],
                point_of_sale=row["point_of_sale"],
                trip_type=row["trip_type"],
                price_kind=row["price_kind"],
                source="collected",
                obs_id=row["obs_id"],
                observed_at=row["observed_at"],
                fare_class=row["fare_class"],
            ))

    if "manual" in query.price_kinds:
        sql = _OVERRIDE_SQL.format(directions=where)
        params = [query.currency, query.point_of_sale, *pairs, start, start, end, end]
        for row in conn.execute(sql, params):
            rows.append(Fare(
                carrier=row["carrier"],
                origin=row["origin"],
                destination=row["destination"],
                travel_date=row["travel_date"],
                amount=row["amount"],
                currency=row["currency"],
                point_of_sale=row["point_of_sale"],
                trip_type=row["trip_type"],
                price_kind="manual",
                source="manual",
                override_id=row["override_id"],
                observed_at=row["created_at"],
            ))
    return rows


def search_db(conn: sqlite3.Connection, query: JourneyQuery) -> JourneySearch:
    """DB에서 후보를 읽어 바로 조합한다."""
    return search(load_fares(conn, query), query)
