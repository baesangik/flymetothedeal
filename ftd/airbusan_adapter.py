"""에어부산(BX) 한국발 일본 왕복 어댑터.

예약 화면이 쓰는 ``POST /web/bookingApi/flightsAvail``을 가는 날과 오는 날을 같게
해서 여행일마다 한 번 부른다. 2026-12-26 실제 화면·응답에서 확인한 계약:

* 날짜별 최저가 칸(``listItineraryListMinFare``)은 국제선에서 전부 0이고,
  ``internationalMinFare``는 ``EE599``로 거절된다. 한 달치를 주는 API가 없다.
* 방향별 운임은 상대편 날짜와 무관하다. 같은 편을 다른 귀국일이나 편도로 조회해도
  같았다. 그래서 방향별 구성가격인 ``calendar`` 행으로 남긴다.
* ``priceAd``는 세금과 유류할증료를 뺀 운임이다. 둘은 ``pubTaxFuel``에 왕복 합계로만
  오고, 한 방향이라도 팔 운임이 없으면 0으로 온다. 그래서 노선마다 편도 조회 한
  번으로 가는 편 몫을 재고, 오는 편 몫은 왕복 합계에서 뺀다. 양방향 운임이 있는
  모든 응답에서 합계가 표본과 같은지 parse가 다시 본다.
* 노선표와 운항일은 ``bookingCity``에 있다. ``intBlockCity``가 화면이 파는 구간,
  ``listRouteYearAvail``이 달력에서 고를 수 있는 날(16진수 한 글자가 나흘)이다.
  비트맵이 없는 노선은 화면도 모든 날을 열어 둔다.
* 팔지 않는 노선은 ``listItineraryFare: []``로 온다. 미운항이라고 밝히지는 않으므로
  :class:`NoFareError`다.
* 요청 축을 되돌려 주는 ``param``까지 null인 빈 응답은 조회 결과가 아니다. 2026-12-26
  04시와 06시 실행 모두 노선 조사와 세금 표본을 합쳐 200번 부른 뒤부터 이것만 왔고,
  04시에 비었던 PUS<->FUK 12-26이 06시에는 정상이었다. 사이트의 요청 한도로 보인다.
  운임 없음으로 읽지 않고 :class:`ParseError`로 중단하며, 그 실행은 더 묻지 않는다.
* 그래서 한 실행은 :data:`SESSION_CALLS`번까지만 부르고 정상 종료한다. 전체에 약
  1,000번이 필요해 하루 다섯 번 실행하고(2026-12-26 사용자 결정), 보강 실행은 그날
  아직 못 본 여행일만 이어서 묻는다. 다 못 채우면 오래 못 본 노선이 다음에 먼저 온다.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as PlaywrightError, Page

from ftd.adapter import (
    AdapterError,
    Observed,
    NoFareError,
    NonIntegerAmountError,
    ParseError,
    PriceObs,
    RawCapture,
    Route,
    assert_parsable,
    capture_fields,
    looks_like_challenge,
    require_supported,
)
from ftd.browser import BotChallengeError, ChromeAdapter

BOOKING_URL = "https://www.airbusan.com/web/individual/booking/international"
CITY_URL = "https://www.airbusan.com/web/bookingApi/bookingCity"
FARE_URL = "https://www.airbusan.com/web/bookingApi/flightsAvail"
DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "data" / "airbusan-browser"
CALENDAR_DAYS = 180
#: 한 노선 안에서 요청 사이에 쉬는 시간(초).
REQUEST_PAUSE_S = 1.5
#: 한 실행(Chrome 세션)에서 부르는 최대 횟수. 200번째까지 정상이었다.
SESSION_CALLS = 198
#: 노선 하나를 시작하는 데 필요한 최소 횟수: 여행일 1번 + 세금 표본 최대 2번.
MIN_ROUTE_CALLS = 3
#: 노선 순서를 정할 때 이보다 오래된 관측은 모두 같게 본다.
MAX_STALE = timedelta(days=7)


@dataclass(frozen=True)
class Surcharge:
    """한 노선의 방향별 세금·유류할증료(원). 응답이 합계만 줘서 따로 잰다."""

    out_tax: int
    out_fuel: int
    in_tax: int
    in_fuel: int


def _integer(value, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise NonIntegerAmountError(f"에어부산 {label}={value!r} (수가 아니다)")
    if value != int(value):
        raise NonIntegerAmountError(f"에어부산 {label}={value!r} (정수가 아니다)")
    if value < 0:
        raise ParseError(f"에어부산 {label}={value!r} (음수)")
    return int(value)


def request_body(o: str, d: str, day: date, *, one_way: bool = False,
                 back: date | None = None) -> str:
    """화면이 보내는 것과 같은 성인 1명 조회 본문. ``back``이 없으면 당일 왕복이다."""
    text = day.isoformat()
    return urlencode({
        "bookingCategory": "Individual", "focYn": "N",
        "tripType": "OW" if one_way else "RT",
        "depCity1": o, "depCity2": "" if one_way else d, "depCity3": "", "depCity4": "",
        "arrCity1": d, "arrCity2": "" if one_way else o, "arrCity3": "", "arrCity4": "",
        "depDate1": text, "depDate2": "" if one_way else (back or day).isoformat(),
        "depDate3": "", "depDate4": "", "itinNo": "", "openReturnYN": "",
        "paxCountCorp": 0, "paxCountAd": 1, "paxCountCh": 0, "paxCountIn": 0,
    })


def offered_from_cities(payload: dict, carrier: str = "BX") -> tuple[list[Route], dict]:
    """``bookingCity``에서 한국→일본 노선과 공항을 뽑는다(순수함수)."""
    try:
        cities = {item["code"]: item for item in payload["city"]}
        korea = {c for c, item in cities.items() if item["abbr"] == "한국"}
        # ctlval1은 국가 코드+숫자. 같은 JP를 쓰는 이벤트용 가짜 도시는 abbr로 뺀다.
        japan = {c for c, item in cities.items()
                 if item["ctlval1"].startswith("JP") and item["abbr"] != "이벤트"}
        routes, airports = [], {}
        for item in payload["intBlockCity"]:
            origin = item["depCity"]
            if origin not in korea:
                continue
            for destination in item["arrCity"].split(","):
                if destination not in japan:
                    continue
                routes.append(Route(carrier, origin, destination))
                for code, country in ((origin, "KR"), (destination, "JP")):
                    airports[code] = {
                        "iata": code, "name": cities[code]["descr"], "country": country,
                    }
    except (KeyError, TypeError, AttributeError) as exc:
        raise AdapterError(f"에어부산 노선 데이터 구조가 바뀌었다: {exc!r}") from exc
    return routes, airports


def _open_days(bitmap: str, year: int) -> set[date]:
    first = date(year, 1, 1)
    return {
        first + timedelta(days=index * 4 + bit)
        for index, char in enumerate(bitmap) for bit in range(4)
        if int(char, 16) & (8 >> bit)
    }


def travel_days(payload: dict, o: str, d: str, today: date,
                days: int = CALENDAR_DAYS) -> list[date]:
    """화면 달력에서 고를 수 있는 여행일(순수함수). 한 방향이라도 열려 있으면 넣는다.

    끝은 일본 노선 비트맵에 있는 마지막 운항일이다. 그 뒤는 비트맵이 없는 노선도
    편만 보이고 운임이 없었다(2027-03-28 이후, 2026-12-26 확인).
    """
    try:
        routes, _ = offered_from_cities(payload)
        pairs = {(r.origin, r.destination) for r in routes}
        maps: dict[tuple[str, str, int], set[date]] = {}
        for item in payload["listRouteYearAvail"]:
            a, b, year = item["depCity"], item["arrCity"], int(item["depYear"])
            if (a, b) in pairs or (b, a) in pairs:
                maps[a, b, year] = _open_days(item["julianAvail"], year)
    except (KeyError, TypeError, ValueError) as exc:
        raise AdapterError(f"에어부산 운항일 데이터 구조가 바뀌었다: {exc!r}") from exc
    end = today + timedelta(days=days - 1)
    every = [day for opened in maps.values() for day in opened if day >= today]
    if every:
        end = min(end, max(every))

    # 이 노선에 비트맵이 하나라도 있으면 있는 방향만 보고, 마지막 비트맵 연도 뒤는
    # 닫힌 것으로 본다. 화면은 열어 두지만 끝난 부정기편(IBR, TOY)이라 조회가 비었다.
    known = {}
    for (a, b, year) in maps:
        if (a, b) in ((o, d), (d, o)):
            known[a, b] = max(year, known.get((a, b), year))

    def is_open(day: date) -> bool:
        if not known:
            return True
        return any(
            day in maps[a, b, day.year] if (a, b, day.year) in maps else day.year < last
            for (a, b), last in known.items()
        )

    window = [today + timedelta(days=i) for i in range((end - today).days + 1)]
    return [day for day in window if is_open(day)]


def _is_blank(body: bytes) -> bool:
    """요청 축(``param``)이 null인 빈 응답인지. 조회가 처리되지 않았다는 뜻이다."""
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and "param" in payload and payload["param"] is None


def _legs(body: bytes, expected: list[tuple[str, str, str]]):
    """응답을 방향별 ``(운임, extras)``와 ``(세금, 유류)`` 합계로 읽는다(순수함수).

    ``expected``는 요청한 (출발, 도착, YYYY-MM-DD). 노선 자체가 없으면 None이다.
    """
    try:
        payload = json.loads(body)
        if payload["errorCode"] or payload["error"]:
            raise ParseError(
                f"에어부산 조회 오류: {payload['errorCode']} {payload['errorDesc']}"
            )
        if _is_blank(body):
            raise ParseError(
                f"에어부산이 요청 축 없는 빈 응답을 줬다(요청 한도로 추정): 요청={expected}"
            )
        param = payload["param"]
        for index, (origin, destination, day) in enumerate(expected, 1):
            wire = tuple(param[f"{key}{index}"] for key in ("depCity", "arrCity", "depDate"))
            if wire != (origin, destination, day.replace("-", "")):
                raise ParseError(f"에어부산 req != wire: 요청={expected}, wire={wire}")
        itineraries = payload["listItineraryFare"]
        if itineraries == []:
            return None
        if len(itineraries) != len(expected):
            raise ParseError(f"에어부산 응답이 {len(itineraries)}방향이다")
        legs = []
        for item, (origin, destination, day) in zip(itineraries, expected):
            wire = (item["depCity"], item["arrCity"], item["depDate"])
            if wire != (origin, destination, day.replace("-", "")):
                raise ParseError(
                    f"에어부산 req != wire: 요청={(origin, destination, day)}, wire={wire}"
                )
            best = None
            for flight in item["listFlight"]:
                if flight["depDate"] != item["depDate"]:
                    raise ParseError(f"에어부산 편 날짜가 다르다: {flight['depDate']}")
                if flight["noOp"] or flight["flXX"]:
                    continue
                for cls in flight["listCls"]:
                    if cls["disabled"] or _integer(cls["avail"], "avail") == 0:
                        continue
                    group = cls["mplusnM"] + cls["mplusnN"]
                    if cls["mplusnM"] > 0 and cls["mplusnN"] > 0 and 1 % group:
                        continue   # M+N 묶음 운임. 화면도 1명에게는 막는다
                    if cls["currency"] != "KRW":
                        raise ParseError(f"에어부산 통화={cls['currency']!r}")
                    fare = _integer(cls["priceAd"], "priceAd")
                    if fare == 0:
                        raise ParseError("에어부산 판매 운임이 0이다")
                    if best is None or fare < best[0]:
                        best = (fare, {
                            "flightNo": flight["flightNo"], "depTime": flight["depTime"],
                            "cls": cls["cls"], "subCls": cls["subCls"],
                            "seats": cls["avail"],
                        })
            legs.append(best or (None, {"flights": len(item["listFlight"])}))
        total = payload["pubTaxFuel"]
        if all(fare is not None for fare, _ in legs) and total["currency"] != "KRW":
            raise ParseError(f"에어부산 세금 통화={total['currency']!r}")
        surcharge = (_integer(total["taxAd"], "taxAd"), _integer(total["fuelAd"], "fuelAd"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParseError("에어부산 응답이 JSON이 아니다") from exc
    except (KeyError, TypeError, AttributeError) as exc:
        raise ParseError(f"에어부산 응답 구조가 바뀌었다: {exc!r}") from exc
    return legs, surcharge


def split_surcharge(round_trip: tuple[int, int], one_way: tuple[int, int]) -> Surcharge:
    """왕복 합계에서 편도(가는 편) 몫을 빼 방향별로 가른다."""
    result = Surcharge(one_way[0], one_way[1],
                       round_trip[0] - one_way[0], round_trip[1] - one_way[1])
    # 한국·일본 모두 출발세가 있으므로 어느 쪽도 0 이하일 수 없다. 유류는 0일 수 있다.
    if min(result.out_tax, result.in_tax) <= 0 or min(result.out_fuel, result.in_fuel) < 0:
        raise ParseError(f"에어부산 세금을 방향별로 가를 수 없다: {round_trip}, {one_way}")
    return result


class AirBusanAdapter(ChromeAdapter):
    """에어부산 한국 POS/KRW 한국발 일본 왕복 수집기."""

    carrier = "BX"
    parser_version = "airbusan-avail-1"

    label = "에어부산"
    booking_url = BOOKING_URL

    def __init__(self, *, profile_dir: Path | str | None = DEFAULT_PROFILE,
                 channel: str = "chrome", timeout_ms: int = 30_000,
                 calendar_days: int = CALENDAR_DAYS,
                 request_pause_s: float = REQUEST_PAUSE_S):
        super().__init__(profile_dir=profile_dir, channel=channel, timeout_ms=timeout_ms)
        self.calendar_days = calendar_days
        self.request_pause_s = request_pause_s
        self._cities: dict | None = None
        self._calls = 0
        self._pending: dict[tuple[str, str], list[date]] = {}
        self._measured: dict[tuple[str, str], Surcharge] = {}

    def _ready_locator(self, page: Page):
        return page.locator("#container")

    def _call(self, page: Page, url: str, body: str | None = None) -> dict:
        """페이지 안에서 화면과 같은 XHR 형식으로 부르고 받은 바이트를 돌려준다."""
        self._calls += 1
        result = page.evaluate(
            """async ({url, body, timeout}) => {
                const abort = new AbortController();
                const timer = setTimeout(() => abort.abort(), timeout);
                const headers = {'X-Requested-With': 'XMLHttpRequest'};
                if (body !== null) headers['Content-Type'] =
                    'application/x-www-form-urlencoded; charset=UTF-8';
                try {
                    const r = await fetch(url, {
                        method: body === null ? 'GET' : 'POST', body, headers,
                        credentials: 'include', cache: 'no-store', signal: abort.signal});
                    const bytes = new Uint8Array(await r.arrayBuffer());
                    let text = '';
                    for (const b of bytes) text += String.fromCharCode(b);
                    return {status: r.status, type: r.headers.get('content-type'),
                            body: btoa(text)};
                } finally { clearTimeout(timer); }
            }""",
            {"url": url, "body": body, "timeout": self.timeout_ms},
        )
        return {**result, "body": base64.b64decode(result["body"])}

    def _discover_offered_routes(self) -> list[Route]:
        try:
            result = self._call(self._ensure_page(), CITY_URL)
        except PlaywrightError as exc:
            raise AdapterError(f"에어부산 노선 조사 요청 실패: {exc}") from exc
        text = result["body"].decode("utf-8", "ignore")
        if result["status"] in (403, 429) or looks_like_challenge(text):
            raise BotChallengeError(f"에어부산 노선 조사: HTTP {result['status']} 차단; 중단")
        if result["status"] != 200:
            raise AdapterError(f"에어부산 노선 조사: HTTP {result['status']}")
        try:
            self._cities = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AdapterError("에어부산 노선 조사 응답이 JSON이 아니다") from exc
        routes, airports = offered_from_cities(self._cities, self.carrier)
        self._airport_rows.update(airports)
        return routes

    def _days(self, o: str, d: str, today: date) -> list[date]:
        # 남은 운항일이 없어도 한 번은 물어서 "운임 없음"을 원본으로 남긴다.
        return (travel_days(self._cities, o, d, today, self.calendar_days)
                or [today + timedelta(days=30)])

    def out_of_calls(self) -> bool:
        """이 실행에서 노선을 더 시작할 수 없는지. 러너가 노선마다 묻는다."""
        return SESSION_CALLS - self._calls < MIN_ROUTE_CALLS

    def plan(self, routes: list[Route], observed: list[Observed],
             since: str | None) -> list[Route]:
        """이번에 물을 노선을 오래 못 본 순서로 돌려준다.

        ``since``가 있으면 그 뒤에 본 여행일은 빼고, 남은 날이 없는 노선도 뺀다.
        그 뒤에 잰 세금·유류 표본은 다시 쓴다(합계가 달라졌으면 parse가 중단한다).
        """
        now = datetime.now(ZoneInfo("UTC"))
        oldest = (now - MAX_STALE).timestamp()
        last: dict[tuple[str, str, str], str] = {}
        for item in observed:
            key = (item.origin, item.destination, item.travel_date)
            last[key] = max(last.get(key, ""), item.captured_at)
            fragment = urlsplit(item.request_url).fragment
            if since is not None and item.captured_at >= since and fragment:
                self._measured[item.origin, item.destination] = Surcharge(
                    **{name: int(value) for name, value in parse_qsl(fragment)})

        today = now.astimezone(ZoneInfo("Asia/Seoul")).date()
        ranked = []
        for route in routes:
            o, d = route.origin, route.destination
            seen = {day: last.get((o, d, day.isoformat()), "")
                    for day in self._days(o, d, today)}
            days = [day for day, at in seen.items() if since is None or at < since]
            if not days:
                continue
            self._pending[o, d] = days
            ages = [max(oldest, datetime.fromisoformat(seen[day]).timestamp())
                    if seen[day] else oldest for day in days]
            ranked.append((sum(ages) / len(ages), route))
        return [route for _, route in sorted(ranked, key=lambda pair: pair[0])]

    def fetch(self, o: str, d: str, trip_type: str, pos: str) -> list[RawCapture]:
        require_supported(self, o, d, trip_type, pos, label=self.label)
        page = self._ensure_page()
        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        days = self._pending.get((o, d)) or self._days(o, d, today)

        fetched: list[tuple[dict, dict]] = []
        cut = sold = False
        surcharge = self._measured.get((o, d))
        out_day: date | None = None    # 가는 편 운임이 있던 첫날
        pair: tuple[date, date] | None = None   # 날짜가 다른 표본 후보
        for day in days:
            # 세금 표본에 쓸 두 번은 남겨 둔다. 남은 날은 다음 실행이 잇는다.
            reserve = 2 if surcharge is None else 0
            if fetched and SESSION_CALLS - self._calls <= reserve:
                cut = True
                break
            time.sleep(self.request_pause_s)
            body = request_body(o, d, day)
            common = capture_fields(
                self, endpoint="avail_rt", request_url=FARE_URL, request_method="POST",
                request_body=body, o=o, d=d, date_from=day, date_to=day,
            )
            try:
                result = self._call(page, FARE_URL, body)
            except PlaywrightError as exc:
                fetched.append((common, {"transport_error": f"{type(exc).__name__}: {exc}"}))
                pair = None
                break
            fetched.append((common, {
                "http_status": result["status"], "content_type": result["type"],
                "body": result["body"],
            }))
            if result["status"] != 200 or looks_like_challenge(
                result["body"].decode("utf-8", "ignore")
            ) or _is_blank(result["body"]):
                if _is_blank(result["body"]):
                    self._calls = SESSION_CALLS   # 이 세션에서는 더 물어도 빈 응답이다
                pair = None
                break
            if surcharge is None:
                out_sold, in_sold = self._sold(result["body"], o, d, day)
                sold = sold or out_sold or in_sold
                if out_sold and in_sold:
                    surcharge = self._measure(page, o, d, day, day, result["body"])
                if out_sold and out_day is None:
                    out_day = day
                if in_sold and out_day is not None and pair is None:
                    pair = (out_day, day)
        # 양방향이 다 팔리는 날이 없으면 가는 날과 오는 날을 달리해 한 번 더 잰다.
        if surcharge is None and pair is not None:
            surcharge = self._measure(page, o, d, *pair)
        if cut and sold and surcharge is None:
            # 표본을 잴 날에 닿기 전에 횟수가 끝났다. 총액을 만들 수 없는 앞쪽 몇 건은
            # 실패로 남기지 않고 다음 실행이 처음부터 다시 묻는다.
            self._calls = SESSION_CALLS
            return []

        # '#' 뒤는 전송되지 않는다. 재파싱할 수 있게 표본을 원본 옆에 남긴다.
        url = FARE_URL if surcharge is None else f"{FARE_URL}#{urlencode(vars(surcharge))}"
        return [RawCapture(**{**common, "request_url": url}, **result)
                for common, result in fetched]

    @staticmethod
    def _sold(body: bytes, o: str, d: str, day: date) -> tuple[bool, bool]:
        """방향별로 팔 운임이 있는지. 깨진 응답은 저장한 뒤 parse가 중단하게 둔다."""
        text = day.isoformat()
        try:
            read = _legs(body, [(o, d, text), (d, o, text)])
        except ParseError:
            return False, False
        if read is None:
            return False, False
        (out_fare, _), (in_fare, _) = read[0]
        return out_fare is not None, in_fare is not None

    def _sample(self, page: Page, body: str,
                expected: list[tuple[str, str, str]]) -> tuple[int, int] | None:
        """표본 조회의 (세금, 유류) 합계. 한 방향이라도 매진이면 None."""
        time.sleep(self.request_pause_s)
        try:
            result = self._call(page, FARE_URL, body)
        except PlaywrightError as exc:
            raise AdapterError(f"에어부산 세금 표본 요청 실패: {exc}") from exc
        if result["status"] in (403, 429):
            raise BotChallengeError(f"에어부산 세금 표본: HTTP {result['status']} 차단; 중단")
        if result["status"] != 200:
            raise AdapterError(f"에어부산 세금 표본: HTTP {result['status']}")
        read = _legs(result["body"], expected)
        if read is None or any(fare is None for fare, _ in read[0]):
            return None
        return read[1]

    def _measure(self, page: Page, o: str, d: str, out_day: date, in_day: date,
                 round_trip: bytes | None = None) -> Surcharge | None:
        """왕복 합계와 편도 조회로 방향별 세금·유류를 잰다. 그 사이 매진이면 None."""
        out_leg, in_leg = (o, d, out_day.isoformat()), (d, o, in_day.isoformat())
        if round_trip is not None:
            total = _legs(round_trip, [out_leg, in_leg])[1]
        else:
            total = self._sample(page, request_body(o, d, out_day, back=in_day),
                                 [out_leg, in_leg])
        if total is None:
            return None
        single = self._sample(page, request_body(o, d, out_day, one_way=True), [out_leg])
        return None if single is None else split_surcharge(total, single)

    def capture_directions(self, cap: RawCapture) -> list[tuple[str, str]]:
        return [(cap.req_origin, cap.req_destination), (cap.req_destination, cap.req_origin)]

    def parse(self, cap: RawCapture) -> list[PriceObs]:
        assert_parsable(cap, {"avail_rt"}, label=self.label)
        if (cap.req_trip_type, cap.req_pos, cap.req_currency) != ("RT", "KOR", "KRW"):
            raise ParseError("에어부산 파서가 지원하지 않는 요청 축이다")
        o, d, day = cap.req_origin, cap.req_destination, cap.req_date_from
        if cap.req_date_to != day or cap.request_body != request_body(
            o, d, date.fromisoformat(day)
        ):
            raise ParseError("에어부산 POST 본문이 요청 축과 다르다")
        read = _legs(cap.body, [(o, d, day), (d, o, day)])
        if read is None:
            raise NoFareError(f"{o}<->{d} {day}: 조회 결과 없음(운항 여부 불명)")
        legs, total = read

        priced = [fare is not None for fare, _ in legs]
        surcharge = None
        if any(priced):
            try:
                context = dict(parse_qsl(urlsplit(cap.request_url).fragment))
                surcharge = Surcharge(**{key: int(value) for key, value in context.items()})
            except (TypeError, ValueError) as exc:
                raise ParseError(f"{o}<->{d} {day}: 세금·유류 표본이 없다") from exc
        if all(priced) and total != (surcharge.out_tax + surcharge.in_tax,
                                     surcharge.out_fuel + surcharge.in_fuel):
            raise ParseError(
                f"에어부산 {o}<->{d} {day} 세금·유류 합계가 표본과 다르다: "
                f"응답={total}, 표본={surcharge}"
            )

        rows = []
        for (fare, extras), origin, destination, kind in (
            (legs[0], o, d, "RT_OUT"), (legs[1], d, o, "RT_IN"),
        ):
            amount = None
            if fare is not None:
                tax, fuel = (
                    (surcharge.out_tax, surcharge.out_fuel) if kind == "RT_OUT"
                    else (surcharge.in_tax, surcharge.in_fuel)
                )
                amount = fare + tax + fuel
                extras = {**extras, "fareAmount": fare, "taxAmount": tax, "fuelAmount": fuel}
            rows.append(PriceObs(
                carrier=self.carrier, origin=origin, destination=destination,
                travel_date=day, trip_type=kind, point_of_sale=cap.req_pos,
                currency=cap.req_currency, price_kind="calendar", amount=amount,
                extras=extras,
            ))
        return rows
