"""추천할 여정 몇 개의 편명·시각·가격을 구글 항공권에서 확인한다(fli 사용).

수집이 아니다. 결과를 DB에 넣지 않고, 전 날짜를 훑는 데 쓰지 않는다. fli는 비공식
도구라 막히거나 비어 올 수 있으므로 **0건을 매진으로 읽지 않는다**. 그때는 확인하지
못한 것(:class:`Unavailable`)이고, 화면은 구글 링크를 대신 보여 준다.

fli는 다구간을 지원하지 않는다. 그래서 들어가는 도시와 나오는 도시가 다르면 같은
항공사 왕복을 두 번 찾아 가는 편과 오는 편을 따로 얻는다. 그 왕복 총액이 우리 관측의
합과 맞는지로 가격이 움직였는지 본다. 공항·날짜가 요청과 다른 편은 버린다.
"""

from __future__ import annotations

import base64
import threading
import time
from collections import deque
from dataclasses import dataclass

#: 구글에 보내는 요청 사이 간격(초)과 하루 상한. 몰아치면 막힌다는 신고가 있다.
SPACING_S = 1.0
DAILY_LIMIT = 300
TTL_S = 3600
RETRY_S = 300


class Unavailable(RuntimeError):
    """확인하지 못했다. 매진이나 미운항이라는 뜻이 아니다."""


@dataclass(frozen=True)
class Flight:
    number: str          # 예: LJ721
    origin: str
    destination: str
    departs: str         # 현지 시각 2027-05-07T07:55
    arrives: str
    price: int           # 이 편을 낀 왕복 최저 총액(원)


def google_url(legs: list[tuple[str, str, str]], carrier: str) -> str:
    """(날짜, 출발, 도착) 구간과 항공사를 채운 구글 항공권 화면 주소.

    공식 문서가 없는 형식이라 바뀔 수 있다. 2026-12-27에 왕복과 다구간을 화면에서 확인했다.
    """
    def field(number: int, value: str | bytes) -> bytes:
        raw = value.encode() if isinstance(value, str) else value
        return bytes([number << 3 | 2, len(raw)]) + raw

    def airport(code: str) -> bytes:
        return b"\x08\x01" + field(2, code)

    body = b"\x08\x1c\x10\x02" + b"".join(
        field(3, field(2, day) + b"\x28\x00" + field(6, carrier)
              + field(13, airport(a)) + field(14, airport(b)))
        for day, a, b in legs
    )
    is_round = len(legs) == 2 and legs[0][1:] == legs[1][:0:-1]
    body += b"\x40\x01\x48\x01\x98\x01" + (b"\x01" if is_round else b"\x03")
    tfs = base64.urlsafe_b64encode(body).decode().rstrip("=")
    return f"https://www.google.com/travel/flights/search?tfs={tfs}&hl=ko&gl=KR&curr=KRW"


class Checker:
    """왕복 1건을 찾아 (가는 편들, 오는 편들)을 돌려준다. 한 번 받은 것은 잠시 기억한다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[tuple, tuple[float, object]] = {}
        self._sent: deque[float] = deque()

    def round_trip(self, carrier: str, home: str, city: str, depart: str,
                   back: str) -> tuple[list[Flight], list[Flight]]:
        key = carrier, home, city, depart, back
        with self._lock:      # 한 번에 하나씩. 같은 요청이 겹쳐 나가지 않는다
            until, value = self._cache.get(key, (0.0, None))
            if time.monotonic() >= until:
                try:
                    value, ttl = self._search(*key), TTL_S
                except Unavailable as exc:
                    value, ttl = exc, RETRY_S
                self._cache[key] = time.monotonic() + ttl, value
        if isinstance(value, Unavailable):
            raise Unavailable(str(value))
        return value

    def _tick(self) -> None:
        """요청 하나를 보내기 전에 하루 상한과 간격을 지킨다."""
        now = time.monotonic()
        while self._sent and now - self._sent[0] > 86400:
            self._sent.popleft()
        if len(self._sent) >= DAILY_LIMIT:
            raise Unavailable("오늘 확인할 수 있는 횟수를 다 썼습니다.")
        if self._sent and now - self._sent[-1] < SPACING_S:
            time.sleep(SPACING_S - (now - self._sent[-1]))
        self._sent.append(time.monotonic())

    def _search(self, carrier: str, home: str, city: str, depart: str,
                back: str) -> tuple[list[Flight], list[Flight]]:
        try:
            from fli.models import (
                Airline, Airport, FlightSearchFilters, FlightSegment, MaxStops, PassengerInfo,
                SortBy, TripType,
            )
            from fli.search import SearchFlights
        except ImportError as exc:
            raise Unavailable("이 서버에는 확인 도구가 없습니다.") from exc
        try:
            airline = Airline[carrier if carrier[0].isalpha() else f"_{carrier}"]
            a, b = Airport[home], Airport[city]
        except KeyError as exc:
            raise Unavailable(f"확인 도구가 모르는 코드: {exc}") from exc

        filters = FlightSearchFilters(
            trip_type=TripType.ROUND_TRIP, passenger_info=PassengerInfo(adults=1),
            flight_segments=[
                FlightSegment(departure_airport=[[x, 0]], arrival_airport=[[y, 0]], travel_date=day)
                for x, y, day in ((a, b, depart), (b, a, back))
            ],
            stops=MaxStops.NON_STOP, sort_by=SortBy.CHEAPEST, airlines=[airline],
        )
        try:
            search = SearchFlights()
            self._tick()
            # 첫 화면에 가는 편 전부와 편마다의 왕복 최저가가 있다. 공개 함수(search)는 오는 편과
            # 짝지은 것만 돌려주고 같은 화면을 다시 받으므로, 그 안의 두 단계를 직접 부른다
            # (버전은 pyproject.toml에 고정). 요청은 단계마다 한 번이다.
            money = {"currency": "KRW", "language": None, "country": "KR"}
            firsts = search._fetch_flights(filters, capture_session=False, **money) or []
            outs = _flights([(x, x.price) for x in firsts], home, city, depart)
            if not outs:
                raise Unavailable("구글에서 이 날짜의 직항편을 찾지 못했습니다.")
            self._tick()
            pairs = search._expand_multi_leg(firsts, filters, top_n=1, **money) or []
        except Unavailable:
            raise
        except Exception as exc:
            raise Unavailable(f"구글 확인 실패: {type(exc).__name__}") from exc
        backs = _flights([(pair[1], pair[-1].price) for pair in pairs], city, home, back)
        if not backs:
            raise Unavailable("구글에서 돌아오는 편을 찾지 못했습니다.")
        return outs, backs


def _flights(rows, origin: str, destination: str, day: str) -> list[Flight]:
    """fli 결과를 옮긴다. 요청과 다른 공항·날짜, 통화가 원이 아닌 것, 값이 없는 것은 버린다."""
    found: dict[str, Flight] = {}
    for result, price in rows:
        if len(result.legs) != 1 or not price or result.currency not in (None, "KRW"):
            continue
        leg = result.legs[0]
        a, b = leg.departure_airport.name, leg.arrival_airport.name
        if (a, b) != (origin, destination) or leg.departure_datetime.date().isoformat() != day:
            continue
        flight = Flight(
            leg.airline.name.lstrip("_") + str(leg.flight_number), a, b,
            leg.departure_datetime.isoformat(timespec="minutes"),
            leg.arrival_datetime.isoformat(timespec="minutes"), round(price),
        )
        if flight.number not in found or flight.price < found[flight.number].price:
            found[flight.number] = flight
    return sorted(found.values(), key=lambda f: (f.price, f.departs))
