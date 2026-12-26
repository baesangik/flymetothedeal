"""집에어(ZG) 한국발 일본 왕복 달력 어댑터.

예약 화면이 쓰는 날짜별 최저가 API(``GET /v1/flights/calendar``)를 방향마다 한 번
부른다. 2026-12-27 실제 화면·응답에서 확인한 계약은 다음과 같다.

* 노선은 ``/v2/flights/routes``, 공항 정보(시간대 포함)는 첫 화면의
  ``window.__NUXT__``에 있다. 경유는 두 구간짜리 노선으로 오므로 뺀다.
* 요청에 왕복/편도 구분이 없다. 왕복 예약 화면이 방향별로 따로 불러 쓰는 값이라
  다른 항공사와 같이 ``RT_OUT``/``RT_IN``으로 남긴다.
* **금액은 세금 포함이다.** 편별 조회의 운임 + 세금과 같았다
  (138,000 + 24,000 = 162,000). 일본발 원화는 엔화 운임을 환산한 값이다.
* ``standardAmount: "0"``은 일반석 매진이다. 풀플랫석은 최저가에 섞지 않고
  extras에만 둔다.
* **시각은 UTC다.** 나리타 08:55 출발은 전날 ``23:55Z``로 온다. 여행일은 출발
  공항 현지 날짜로 바꿔서 쓴다(:func:`ftd.adapter.airport_time`).
* 서버는 기간을 UTC 날짜로 자른다. 월별로 물으면 나리타발 매월 1일의 두 편이
  두 응답으로 갈라져 가격이 틀린다(예약 화면이 실제로 그렇다). 그래서 하루 앞부터
  한 번에 받고, 양 끝의 반쪽짜리 날은 버린다.

날짜가 밀리면 전 행이 조용히 틀리므로 UTC 여부를 세 번 확인한다.

1. 수집 전에 운항 정보 API(``/v1/info/flights``)에 **현지 날짜**로 물어, 받은
   시각을 바꾼 날짜가 물은 날짜와 같은지 본다(:func:`check_clock`).
2. 달력의 그날 첫 편과 마지막 편이 바꾼 뒤에도 같은 날이어야 한다.
3. 바꾼 출발 시각이 새벽(0~5시)이면 중단한다. 현지 시각을 UTC로 잘못 읽으면
   15~20시 출발편이 여기에 걸린다.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as PlaywrightError, Page

from ftd.adapter import (
    AdapterError,
    BotChallengeError,
    NoFareError,
    ParseError,
    PriceObs,
    RawCapture,
    Route,
    airport_time,
    assert_parsable,
    capture_fields,
    require_supported,
)
from ftd.browser import ChromeAdapter, request_in_page

log = logging.getLogger("ftd.zipair")

BOOKING_URL = "https://www.zipair.net/ko"
API_URL = "https://bff.zipair.net"
ROUTES_URL = f"{API_URL}/v2/flights/routes?language=ko"
CALENDAR_URL = f"{API_URL}/v1/flights/calendar"
STATUS_URL = f"{API_URL}/v1/info/flights"
DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "data" / "zipair-browser"
CALENDAR_DAYS = 180
REQUEST_PAUSE_S = 3.0
PASSENGERS = {"adult": "1", "childA": "0", "childB": "0", "childC": "0", "infant": "0"}
#: 현지 출발 시각으로 볼 수 있는 가장 이른 시. 나리타는 0~6시에 뜨지 않는다.
EARLIEST_HOUR = 6
#: 세금 포함 원화가 이보다 싸면 통화가 바뀐 것으로 본다(인천 출발 세금만 24,000원).
MIN_KRW = 24000
_COUNTRIES = {"KOR": "KR", "JPN": "JP"}


def offered_from_site(airport_info, payload, carrier: str = "ZG",
                      ) -> tuple[list[Route], dict[str, dict]]:
    """공항 정보와 노선 응답에서 한국→일본 직항을 뽑는다(순수함수)."""
    try:
        info = {item["code"]: item for item in airport_info}
        legs = {(r[0]["origin"], r[0]["destination"]) for r in payload["routes"] if len(r) == 1}
        routes, airports = [], {}
        for o, d in sorted(legs):
            if (info[o]["countryCode"], info[d]["countryCode"]) != ("KOR", "JPN"):
                continue
            if (d, o) not in legs:
                continue   # 왕복으로 팔 수 없다
            routes.append(Route(carrier, o, d))
            for code in (o, d):
                item = info[code]
                airports[code] = {
                    "iata": code, "name": f"{item['metroGroup']}({item['name']})",
                    "country": _COUNTRIES[item["countryCode"]], "tz": item["timeZoneId"],
                }
    except (KeyError, IndexError, TypeError) as exc:
        raise AdapterError(f"집에어 노선 데이터 구조가 바뀌었다: {exc!r}") from exc
    return routes, airports


def check_clock(payload, o: str, d: str, asked: date, tz: str) -> int:
    """현지 날짜로 물은 운항편의 시각이 정말 UTC인지 본다(순수함수). 편수를 돌려준다."""
    try:
        times = []
        for flight in payload["flights"]:
            if (flight["origin"], flight["destination"]) != (o, d):
                raise ParseError(f"집에어 운항 정보 req != wire: {o}->{d}, {flight}")
            times.append(flight["scheduledDepartureArrivalDateTime"]["departureDate"])
    except (KeyError, TypeError) as exc:
        raise ParseError(f"집에어 운항 정보 구조가 바뀌었다: {exc!r}") from exc
    for text in times:
        local = airport_time(text, tz)
        if local.date() != asked or local.hour < EARLIEST_HOUR:
            raise ParseError(
                f"집에어 {o}->{d} 현지 {asked} 편의 시각 {text}가 {local:%Y-%m-%d %H:%M}"
                f"({tz})로 바뀐다. 시각이 더는 UTC가 아닐 수 있어 중단한다"
            )
    return len(times)


def _amount(value, label: str) -> int | None:
    """``"162000"``을 정수로 바꾼다. ``"0"``은 매진(None)이다."""
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        raise ParseError(f"집에어 {label}={value!r} (정수 금액이 아니다)")
    return int(value) or None


class ZipairAdapter(ChromeAdapter):
    """집에어 한국 POS 한국발 일본 왕복 달력 수집기."""

    carrier = "ZG"
    parser_version = "zipair-calendar-1"

    label = "집에어"
    booking_url = BOOKING_URL

    def __init__(self, *, profile_dir: Path | str | None = DEFAULT_PROFILE,
                 channel: str = "chrome", timeout_ms: int = 30_000,
                 calendar_days: int = CALENDAR_DAYS,
                 request_pause_s: float = REQUEST_PAUSE_S):
        super().__init__(profile_dir=profile_dir, channel=channel, timeout_ms=timeout_ms)
        self.calendar_days = calendar_days
        self.request_pause_s = request_pause_s

    def _ready_locator(self, page: Page):
        return page.get_by_text("항공권 검색", exact=True).first

    def _get_json(self, page: Page, url: str):
        """가격이 아닌 조회(노선, 운항 정보)를 받는다."""
        time.sleep(self.request_pause_s)
        try:
            response = request_in_page(page, url, timeout_ms=self.timeout_ms)
            status, text = response.status, response.body().decode("utf-8", "replace")
        except PlaywrightError as exc:
            raise AdapterError(f"집에어 {url} 요청 실패: {exc}") from exc
        if status in (403, 429):
            raise BotChallengeError(f"집에어 {url}: HTTP {status} 차단 화면; 중단")
        try:
            if status != 200:
                raise ValueError(f"HTTP {status}")
            return json.loads(text)
        except ValueError as exc:
            raise AdapterError(f"집에어 {url}: {exc}, 본문={text[:300]!r}") from exc

    def _discover_offered_routes(self) -> list[Route]:
        page = self._ensure_page()
        info = page.evaluate("() => window.__NUXT__?.state?.airport?.airportInfo")
        if not isinstance(info, list):
            raise AdapterError("집에어 첫 화면에 공항 데이터가 없다")
        routes, airports = offered_from_site(
            info, self._get_json(page, ROUTES_URL), self.carrier
        )
        self._airport_rows.update(airports)
        return routes

    # ------------------------------------------------------------------
    # fetch
    # ------------------------------------------------------------------

    def _verify_clock(self, page: Page, o: str, d: str, today: date) -> None:
        """내일 편을 현지 날짜로 물어 시각이 UTC인지 확인한다. 못 하면 중단."""
        asked, seen = today + timedelta(days=1), 0
        for origin, destination in ((o, d), (d, o)):
            query = urlencode({"origin": origin, "destination": destination,
                               "departureDate": asked.isoformat()})
            seen += check_clock(
                self._get_json(page, f"{STATUS_URL}?{query}"), origin, destination,
                asked, self._airport_rows[origin]["tz"],
            )
        if not seen:
            raise AdapterError(
                f"집에어 {o}<->{d} {asked} 편이 없어 시각이 UTC인지 확인할 수 없다"
            )
        log.info("집에어 %s<->%s 시각 확인: 현지 %s 편 %d개 모두 날짜 일치", o, d, asked, seen)

    def fetch(self, o: str, d: str, trip_type: str, pos: str) -> list[RawCapture]:
        require_supported(self, o, d, trip_type, pos, label=self.label)
        page = self._ensure_page()
        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        self._verify_clock(page, o, d, today)
        captures = []
        for origin, destination, leg in ((o, d, "RT_OUT"), (d, o, "RT_IN")):
            time.sleep(self.request_pause_s)
            captures.append(self._request_capture(page, origin, destination, leg, today))
        return captures

    def _request_capture(self, page: Page, o: str, d: str, leg: str,
                         start: date) -> RawCapture:
        end = start + timedelta(days=self.calendar_days - 1)
        wire_url = f"{CALENDAR_URL}?" + urlencode({
            **PASSENGERS, "routes": f"{o},{d}", "currency": "KRW", "language": "ko",
            # 서버는 UTC 날짜로 자른다. 첫날 아침 편은 UTC로 전날이다.
            "departureDateFrom": (start - timedelta(days=1)).isoformat(),
            "departureDateTo": end.isoformat(),
        })
        # '#' 뒤는 전송되지 않는다. 응답에 없는 방향과 출발 공항 시간대를 원본
        # 옆에 남겨 재파싱할 수 있게 한다.
        context = urlencode({"leg": leg, "tz": self._airport_rows[o]["tz"]})
        common = capture_fields(
            self, endpoint="calendar_rt", request_url=f"{wire_url}#{context}",
            o=o, d=d, date_from=start, date_to=end,
        )
        try:
            response = request_in_page(page, wire_url, timeout_ms=self.timeout_ms)
            return RawCapture(
                **common, http_status=response.status,
                content_type=response.headers.get("content-type"), body=response.body(),
            )
        except PlaywrightError as exc:
            return RawCapture(**common, transport_error=f"{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------
    # 순수 parse
    # ------------------------------------------------------------------

    @staticmethod
    def _request_context(cap: RawCapture) -> tuple[date, date, str, str]:
        parts = urlsplit(cap.request_url)
        try:
            wire = dict(parse_qsl(parts.query, strict_parsing=True))
            context = dict(parse_qsl(parts.fragment, strict_parsing=True))
            leg, tz = context["leg"], context["tz"]
            start = date.fromisoformat(cap.req_date_from)
            end = date.fromisoformat(cap.req_date_to)
        except (KeyError, ValueError) as exc:
            raise ParseError(f"집에어 달력 요청 정보가 잘못됐다: {exc!r}") from exc
        expected = {
            **PASSENGERS, "routes": f"{cap.req_origin},{cap.req_destination}",
            "currency": cap.req_currency, "language": "ko",
            "departureDateFrom": (start - timedelta(days=1)).isoformat(),
            "departureDateTo": end.isoformat(),
        }
        if wire != expected:
            raise ParseError(f"집에어 달력 req != wire: 요청={expected}, wire={wire}")
        if leg not in ("RT_OUT", "RT_IN"):
            raise ParseError(f"집에어 달력 방향={leg!r}")
        return start, end, leg, tz

    def parse(self, cap: RawCapture) -> list[PriceObs]:
        text = assert_parsable(cap, {"calendar_rt"}, label=self.label)
        if (cap.req_trip_type, cap.req_pos, cap.req_currency) != ("RT", "KOR", "KRW"):
            raise ParseError("집에어 파서가 지원하지 않는 요청 축이다")
        start, end, leg, tz = self._request_context(cap)
        route = (cap.req_origin, cap.req_destination)
        rows: dict[date, PriceObs] = {}
        try:
            for item in json.loads(text)["data"]:
                flight, amounts = item["flight"], item["amounts"]["original"]
                wire = (flight["origin"], flight["destination"])
                if wire != route:
                    raise ParseError(f"집에어 달력 req != wire: 요청={route}, wire={wire}")
                times = flight["scheduledDepartureDateTime"]
                first = airport_time(times["earliestDepartureDate"], tz)
                last = airport_time(times["latestDepartureDate"], tz)
                day = first.date()
                if last.date() != day or last < first or first.hour < EARLIEST_HOUR:
                    raise ParseError(
                        f"집에어 {route} 하루치 출발 시각이 현지 {first:%Y-%m-%d %H:%M}~"
                        f"{last:%Y-%m-%d %H:%M}이다. 시각이 더는 UTC가 아닐 수 있다"
                    )
                if day in rows:
                    raise ParseError(f"집에어 {route} 달력에 현지 {day}가 두 번 있다")
                amount = _amount(amounts["standardAmount"], f"{day} standardAmount")
                if amount is not None and amount < MIN_KRW:
                    raise ParseError(
                        f"집에어 {route} {day} 가격 {amount}이 세금보다 싸다. "
                        "통화가 바뀌었을 수 있다"
                    )
                rows[day] = PriceObs(
                    carrier=self.carrier, origin=route[0], destination=route[1],
                    travel_date=day.isoformat(), trip_type=leg, point_of_sale=cap.req_pos,
                    currency=cap.req_currency, price_kind="calendar", amount=amount,
                    extras={
                        "firstDeparture": first.isoformat(), "lastDeparture": last.isoformat(),
                        "fullFlatAmount": _amount(
                            amounts["fullFlatAmount"], f"{day} fullFlatAmount"),
                    },
                )
        except json.JSONDecodeError as exc:
            raise ParseError("집에어 달력 응답이 JSON이 아니다") from exc
        except (KeyError, TypeError) as exc:
            raise ParseError(f"집에어 달력 구조가 바뀌었다: {exc!r}") from exc
        # 양 끝은 UTC로 잘린 반쪽짜리 날이라 버린다.
        kept = [rows[day] for day in sorted(rows) if start <= day <= end]
        if rows and not kept:
            raise ParseError(f"집에어 {route} 달력 날짜가 전부 요청 {start}..{end} 밖이다")
        if all(row.amount is None for row in kept):
            raise NoFareError(f"{route[0]}->{route[1]} {start}..{end}: 파는 일반석이 없다")
        return kept
