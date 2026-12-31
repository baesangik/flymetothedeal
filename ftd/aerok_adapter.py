"""에어로케이(RF) 한국발 일본 왕복 달력 어댑터.

예약 화면이 쓰는 날짜별 최저가 API(``POST /api/getbestfareinfo``)를 기준일마다 한 번
부른다. 한 응답에 가는 편과 오는 편이 함께 온다. 2026-12-26~27 실제 화면·응답에서
확인한 계약은 다음과 같다.

* 노선과 공항 정보는 ``/api/getalloanddpairs``에 있다. 한국 출발은 전부 청주다.
* 모든 조회에 비회원 토큰이 필요하다. 사이트처럼 ``/common/jwt_create``로 받고
  ``Authorization``에 그대로 싣는다. 한 시간 뒤 만료되므로 그 전에 새로 받는다.
* **금액은 세금과 유류할증료를 포함한 총액이다**(2026-12-27 사용자 확인).
* 기준일 앞뒤로 약 30일까지만 준다. 더 길게 물으면 말없이 잘리므로 30일씩 묻는다.
* 기간 안에서도 파는 편이 있는 구간의 날짜만 이어서 온다. 구간 밖 날짜는 행을 만들지
  않는다.
* 판매가 끝나가는 구간에는 기간보다 앞선 지난 날짜가 ``-1.0``으로 뒤에 섞여 온다
  (2026-12-30~31 오비히로 응답). 이 행만 버리고, 가격이 실렸으면 중단한다.
* 같은 날의 가격은 기준일을 바꿔도 같았다. 다만 오는 편은 편도로 물으면 값이 달라서
  방향별 구성가격인 ``RT_OUT``/``RT_IN``으로만 남긴다.
* ``-1.0``은 운항이 없는 날, ``-2.0``은 매진으로 보인다(요일 패턴으로 추정). 항공사가
  뜻을 밝히지 않으므로 둘 다 ``NULL``로 두고 원래 값을 extras에 남긴다. 그 밖의
  음수는 모르는 값이라 중단한다.
* 기간 안에 편이 하나도 없으면 HTTP 400에 ``AVAILABILITY_069``(Flight not found)가
  온다. 없는 노선이나 잘못된 요청도 같은 응답이라 미운항이 아니라
  :class:`NoFareError`다. 파는 노선인데 모든 기간이 이러면 요청이 깨진 것으로 보고
  :class:`ParseError`로 중단한다.
* 응답에 노선이 없어서 ``req != wire``는 요청 URL로만 확인할 수 있다.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as PlaywrightError, Page

from ftd.adapter import (
    AdapterError,
    BotChallengeError,
    NoFareError,
    NonIntegerAmountError,
    ParseError,
    PriceObs,
    RawCapture,
    Route,
    assert_parsable,
    capture_fields,
    require_supported,
)
from ftd.browser import ChromeAdapter

BOOKING_URL = "https://www.aerok.com/ko-KR"
API_URL = "https://api.aerok.co.kr"
TOKEN_URL = f"{API_URL}/common/jwt_create"
ROUTES_URL = f"{API_URL}/api/getalloanddpairs"
FARE_URL = f"{API_URL}/api/getbestfareinfo"
DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "data" / "aerok-browser"
#: 기준일 앞뒤로 묻는 날수. 서버가 이보다 길게는 주지 않는다.
WINDOW_DAYS = 30
#: 오늘부터 이어 붙이는 기간의 수(61일씩, 약 6개월).
WINDOWS = 3
REQUEST_PAUSE_S = 3.0
#: 토큰을 새로 받는 간격(초). 실제 수명은 한 시간이다.
TOKEN_REFRESH_S = 30 * 60
#: 가격 대신 오는 값.
NO_PRICE = {-1: "no_flight", -2: "sold_out"}
_NOT_FOUND = "AVAILABILITY_069"
#: 모든 기간이 비었다는 표시. ``#`` 뒤라 전송되지 않는다.
_ALL_EMPTY = "all_windows_empty"
_MONTHS = {name: i for i, name in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), start=1)}
_CALL_JS = """async ({method, url, token, timeout}) => {
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), timeout);
    try {
        const headers = {'Content-Type': 'application/json'};
        if (token) headers.Authorization = token;
        const r = await fetch(url, {method, headers, signal: abort.signal});
        const bytes = new Uint8Array(await r.arrayBuffer());
        let text = '';
        for (const b of bytes) text += String.fromCharCode(b);
        return {status: r.status, type: r.headers.get('content-type'), body: btoa(text)};
    } finally { clearTimeout(timer); }
}"""


def offered_from_pairs(payload, carrier: str = "RF") -> tuple[list[Route], dict[str, dict]]:
    """노선 응답에서 왕복으로 파는 한국→일본 노선과 공항을 뽑는다(순수함수)."""
    try:
        # 사이트도 FlightType이 빈 항목은 버린다.
        pairs = [p for p in payload["RetrieveOandDPairsRS"]["OandDPairs"] if p["FlightType"]]
        legs = {(p["Origin"]["AirportCode"], p["Destination"]["AirportCode"]) for p in pairs}
        routes, airports = [], {}
        for pair in pairs:
            origin, destination = pair["Origin"], pair["Destination"]
            if (origin["Country"], destination["Country"]) != ("KR", "JP"):
                continue
            o, d = origin["AirportCode"], destination["AirportCode"]
            if (d, o) not in legs:
                continue   # 왕복으로 팔 수 없다
            routes.append(Route(carrier, o, d))
            for item in (origin, destination):
                airports[item["AirportCode"]] = {
                    "iata": item["AirportCode"], "name": item["AirportName"],
                    "country": item["Country"],
                }
    except (KeyError, TypeError) as exc:
        raise AdapterError(f"에어로케이 노선 데이터 구조가 바뀌었다: {exc!r}") from exc
    return routes, airports


def windows(today: date, count: int = WINDOWS) -> list[tuple[date, date, date]]:
    """오늘부터 겹치지 않게 이어지는 (첫날, 기준일, 끝날)."""
    if count < 1:
        raise ValueError("기간은 1개 이상이어야 한다")
    span = timedelta(days=WINDOW_DAYS)
    starts = [today + (2 * span + timedelta(days=1)) * i for i in range(count)]
    return [(start, start + span, start + 2 * span) for start in starts]


def _query(o: str, d: str, base: date) -> dict[str, str]:
    # Possitive는 사이트 API의 철자 그대로다.
    return {
        "Origin": o, "Destination": d, "TripType": "RT", "PointOfPurchase": "KR",
        "DepartureDate": base.isoformat(), "ReturnDate": base.isoformat(),
        "BestFareNegativeDaysOut": str(WINDOW_DAYS),
        "BestFarePossitiveDaysOut": str(WINDOW_DAYS),
    }


def _not_found(status: int | None, body: bytes | None) -> bool:
    if status != 400 or not body:
        return False
    try:
        return json.loads(body)["ErrorType"]["errorCode"] == _NOT_FOUND
    except (ValueError, KeyError, TypeError):
        return False


def _day(value) -> date:
    """``"09-JAN-2027"``을 날짜로 바꾼다. 로캘에 기대지 않는다."""
    try:
        day, month, year = value.split("-")
        return date(int(year), _MONTHS[month], int(day))
    except (AttributeError, KeyError, ValueError) as exc:
        raise ParseError(f"에어로케이 FlightDate={value!r}") from exc


def _fare(item: dict, label: str) -> tuple[int | None, str | None]:
    """한 날짜의 (금액, 가격이 없는 이유)."""
    raw, currency = item["BestFare"], item["Currency"]
    try:
        value = Decimal(raw)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ParseError(f"에어로케이 {label} BestFare={raw!r}") from exc
    if not value.is_finite():
        raise ParseError(f"에어로케이 {label} BestFare={raw!r}")
    if value in NO_PRICE:
        return None, NO_PRICE[int(value)]
    if value <= 0:
        raise ParseError(f"에어로케이 {label} BestFare={raw!r} (모르는 값이다)")
    if currency != "KRW" or item["DecimalPlaces"] != "0":
        raise ParseError(
            f"에어로케이 {label} 통화={currency!r}, 소수 자리={item['DecimalPlaces']!r}"
        )
    if value != value.to_integral_value():
        raise NonIntegerAmountError(f"에어로케이 {label} BestFare={raw!r} (정수가 아니다)")
    return int(value), None


class AeroKAdapter(ChromeAdapter):
    """에어로케이 한국 POS 한국발 일본 왕복 달력 수집기."""

    carrier = "RF"
    parser_version = "aerok-calendar-2"

    label = "에어로케이"
    booking_url = BOOKING_URL

    def __init__(self, *, profile_dir: Path | str | None = DEFAULT_PROFILE,
                 channel: str = "chrome", timeout_ms: int = 30_000,
                 request_pause_s: float = REQUEST_PAUSE_S):
        super().__init__(profile_dir=profile_dir, channel=channel, timeout_ms=timeout_ms)
        self.request_pause_s = request_pause_s
        self._token: str | None = None
        self._token_at = 0.0

    def _ready_locator(self, page: Page):
        # 화면 크기별로 같은 글자가 여러 벌 있고 첫 벌은 숨어 있다.
        return page.get_by_text("출발지", exact=True).filter(visible=True).first

    # ------------------------------------------------------------------
    # 요청
    # ------------------------------------------------------------------

    def _call(self, page: Page, method: str, url: str,
              token: str | None) -> tuple[int, str | None, bytes]:
        time.sleep(self.request_pause_s)
        result = page.evaluate(_CALL_JS, {
            "method": method, "url": url, "token": token, "timeout": self.timeout_ms,
        })
        return result["status"], result["type"], base64.b64decode(result["body"])

    def _get_json(self, page: Page, url: str, token: str | None = None):
        """가격이 아닌 조회(토큰, 노선)를 받는다. 본문에 토큰이 있을 수 있어 남기지 않는다."""
        try:
            status, _, body = self._call(page, "GET", url, token)
        except PlaywrightError as exc:
            raise AdapterError(f"에어로케이 {url} 요청 실패: {exc}") from exc
        if status in (403, 429):
            raise BotChallengeError(f"에어로케이 {url}: HTTP {status} 차단 화면; 중단")
        if status != 200:
            raise AdapterError(f"에어로케이 {url}: HTTP {status}")
        try:
            return json.loads(body)
        except ValueError as exc:
            raise AdapterError(f"에어로케이 {url}: JSON이 아니다") from exc

    def _authorization(self, page: Page) -> str:
        if self._token is None or time.monotonic() - self._token_at > TOKEN_REFRESH_S:
            try:
                token = self._get_json(page, TOKEN_URL)["value"]["token"]
            except (KeyError, TypeError) as exc:
                raise AdapterError("에어로케이 토큰 응답 구조가 바뀌었다") from exc
            if not isinstance(token, str) or not token:
                raise AdapterError("에어로케이 토큰이 비었다")
            self._token, self._token_at = token, time.monotonic()
        return self._token

    def _discover_offered_routes(self) -> list[Route]:
        page = self._ensure_page()
        routes, airports = offered_from_pairs(
            self._get_json(page, ROUTES_URL, self._authorization(page)), self.carrier
        )
        self._airport_rows.update(airports)
        return routes

    def fetch(self, o: str, d: str, trip_type: str, pos: str) -> list[RawCapture]:
        require_supported(self, o, d, trip_type, pos, label=self.label)
        page = self._ensure_page()
        token = self._authorization(page)
        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        captures: list[RawCapture] = []
        for start, base, end in windows(today):
            url = f"{FARE_URL}?{urlencode(_query(o, d, base))}"
            common = capture_fields(
                self, endpoint="calendar_rt", request_url=url, request_method="POST",
                o=o, d=d, date_from=start, date_to=end,
            )
            try:
                status, content_type, body = self._call(page, "POST", url, token)
            except PlaywrightError as exc:
                captures.append(
                    RawCapture(**common, transport_error=f"{type(exc).__name__}: {exc}"))
                break
            captures.append(RawCapture(
                **common, http_status=status, content_type=content_type, body=body))
            if status != 200 and not _not_found(status, body):
                break   # 차단이나 모르는 오류다. 더 묻지 않는다
        if all(_not_found(c.http_status, c.body) for c in captures):
            captures = [replace(c, request_url=f"{c.request_url}#{_ALL_EMPTY}")
                        for c in captures]
        return captures

    # ------------------------------------------------------------------
    # 순수 parse
    # ------------------------------------------------------------------

    @staticmethod
    def capture_directions(cap: RawCapture) -> list[tuple[str, str]]:
        return [(cap.req_origin, cap.req_destination), (cap.req_destination, cap.req_origin)]

    @staticmethod
    def _request_window(cap: RawCapture) -> tuple[date, date]:
        try:
            wire = dict(parse_qsl(urlsplit(cap.request_url).query, strict_parsing=True))
            start = date.fromisoformat(cap.req_date_from)
            end = date.fromisoformat(cap.req_date_to)
        except ValueError as exc:
            raise ParseError(f"에어로케이 달력 요청 정보가 잘못됐다: {exc!r}") from exc
        expected = _query(cap.req_origin, cap.req_destination,
                          start + timedelta(days=WINDOW_DAYS))
        if wire != expected or end - start != timedelta(days=2 * WINDOW_DAYS):
            raise ParseError(f"에어로케이 달력 req != wire: 요청={expected}, wire={wire}")
        return start, end

    def parse(self, cap: RawCapture) -> list[PriceObs]:
        if (cap.req_trip_type, cap.req_pos, cap.req_currency) != ("RT", "KOR", "KRW"):
            raise ParseError("에어로케이 파서가 지원하지 않는 요청 축이다")
        start, end = self._request_window(cap)
        route = f"{cap.req_origin}->{cap.req_destination} {start}..{end}"
        if cap.endpoint == "calendar_rt" and _not_found(cap.http_status, cap.body):
            if urlsplit(cap.request_url).fragment == _ALL_EMPTY:
                raise ParseError(
                    f"에어로케이 {route}: 파는 노선인데 모든 기간이 Flight not found다. "
                    "요청 형식이 바뀌었을 수 있다"
                )
            raise NoFareError(f"{route}: Flight not found (운항 여부 구분 불가)")
        text = assert_parsable(cap, {"calendar_rt"}, label=self.label)
        try:
            result = json.loads(text)["AirAvailabilityRS"]
            legs = (
                (result["departureBestFareInfo"], cap.req_origin, cap.req_destination, "RT_OUT"),
                (result["arrivalBestFareInfo"], cap.req_destination, cap.req_origin, "RT_IN"),
            )
            rows: list[PriceObs] = []
            for items, origin, destination, trip_type in legs:
                rows += self._leg_rows(cap, items, origin, destination, trip_type, start, end)
        except json.JSONDecodeError as exc:
            raise ParseError("에어로케이 달력 응답이 JSON이 아니다") from exc
        except (KeyError, TypeError) as exc:
            raise ParseError(f"에어로케이 달력 구조가 바뀌었다: {exc!r}") from exc
        if all(row.amount is None for row in rows):
            raise NoFareError(f"{route}: 가격이 있는 날이 없다")
        return rows

    def _leg_rows(self, cap: RawCapture, items, origin: str, destination: str,
                  trip_type: str, start: date, end: date) -> list[PriceObs]:
        label = f"{origin}->{destination}"
        if isinstance(items, dict):
            items = [items]   # 사이트도 하나짜리를 배열로 감싼다
        if not isinstance(items, list) or not items:
            raise ParseError(f"에어로케이 {label} 달력이 비었거나 배열이 아니다")
        dated = [(_day(item["FlightDate"]), item) for item in items]
        # 기간 앞의 지난 날짜는 운항 없음(-1.0)일 때만 버린다. 나머지는 아래 검사에 걸린다.
        dated = [(day, item) for day, item in dated
                 if day >= start or item["BestFare"] != "-1.0"]
        if not dated:
            raise ParseError(f"에어로케이 {label} 달력에 요청 기간의 날짜가 없다")
        days = [day for day, _ in dated]
        if days != [days[0] + timedelta(days=i) for i in range(len(days))]:
            raise ParseError(f"에어로케이 {label} 달력 날짜가 이어지지 않는다")
        if days[0] < start or days[-1] > end:
            raise ParseError(
                f"에어로케이 {label} 달력 {days[0]}..{days[-1]}가 요청 {start}..{end} 밖이다"
            )
        rows = []
        for day, item in dated:
            amount, reason = _fare(item, f"{label} {day}")
            rows.append(PriceObs(
                carrier=self.carrier, origin=origin, destination=destination,
                travel_date=day.isoformat(), trip_type=trip_type,
                point_of_sale=cap.req_pos, currency=cap.req_currency,
                price_kind="calendar", amount=amount,
                extras={} if reason is None else {
                    "bestFare": item["BestFare"], "noPrice": reason},
            ))
        return rows
