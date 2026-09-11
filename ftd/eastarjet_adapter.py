"""이스타항공 한국발 일본 왕복 달력 어댑터.

화면 표시 일반 Chrome으로 새 예약 화면을 연다(:mod:`ftd.browser`). 노선은
페이지가 사용하는 ``route/v1`` API의 실제 출발/도착 목록에서 찾고, 가격은 같은
페이지 안에서 ``POST /availability/v1/lowFareCalendar``를 호출해 받은 원본을
저장한다.

2026-09-11 실제 화면 번들과 ICN-KIX 응답에서 확인한 계약은 다음과 같다.

* 한 응답에 출국 ``OUT``과 귀국 ``IN`` 가격이 함께 들어 있다.
* 날짜별 행은 ``calendarDay``, 실제 구간, 통화, ``step``, 총액,
  ``productClass``를 갖는다.
* 화면은 ``productClass`` 끝 글자로 운임 종류를 칠한다. ``E``는 특가,
  ``D``는 할인, ``R``은 일반 운임이다. 실제 국제선 표본에는 IE/ID/IR이 모두
  있었다. 한 날짜에 세 운임을 모두 주는 게 아니라, 그날 표시할 최저 운임의
  등급과 금액 한 개를 준다.
* ``amount``는 화면 설명상 유류할증료와 공항시설사용료를 포함한 1인 예상 총액이다.
  세부 운임/세금은 이 응답에 따로 없다.
* 가격이 없는 날짜는 배열에서 빠진다. 요청 창의 모든 날짜를 양방향으로 채우고,
  빠진 날짜는 ``amount=None``과 ``absent_from_calendar`` 근거를 남긴다.
* 월 중간을 종료일로 요청해도 그 달 판매 종료일까지 더 오는 경우가 있다
  (2027-03-09 요청에 03-27까지 반환). 응답에 실제로 온 뒤쪽 날짜는 버리지 않는다.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import (
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
)

from ftd.adapter import (
    AdapterError,
    BotChallengeError,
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
from ftd.browser import ChromeAdapter, UnsupportedRequest

BOOKING_URL = "https://main.eastarjet.com/search"
API_ROOT = "https://kraken.eastarjet.com"
SESSION_URL = f"{API_ROOT}/passport/v1/session/create"
DEPARTURE_ROUTE_URL = f"{API_ROOT}/route/v1/route/departureRoute"
ARRIVAL_ROUTE_ROOT = f"{API_ROOT}/route/v1/route/arrivalRoute"
FARE_URL = f"{API_ROOT}/availability/v1/lowFareCalendar"
DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "data" / "eastarjet-browser"
CALENDAR_DAYS = 180
CALENDAR_MONTHS_PER_REQUEST = 3
MAX_CALENDAR_OVERFLOW_DAYS = 31

# 사이트 번들의 공항 표시 함수가 별도로 "모든 공항" 이름을 붙이는 광역 코드다.
# 한국 출발지에서는 SEL만 해당하지만, 같은 근거를 한곳에 보존한다.
AGGREGATE_STATIONS = frozenset({"SEL", "TAP"})

_DATE_KEY = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_MONTH_KEY = re.compile(r"\d{6}\Z")
_FARE_CATEGORIES = {"E": "special", "D": "discount", "R": "regular"}

__all__ = [
    "BotChallengeError",
    "EastarJetAdapter",
    "UnsupportedRequest",
    "BOOKING_URL",
    "FARE_URL",
    "CALENDAR_DAYS",
]


def _month_end(day: date, months_ahead: int) -> date:
    """day가 속한 달에서 months_ahead개월 뒤의 말일."""
    month_index = day.year * 12 + day.month - 1 + months_ahead
    year, zero_based_month = divmod(month_index, 12)
    next_month_index = year * 12 + zero_based_month + 1
    next_year, next_zero_based_month = divmod(next_month_index, 12)
    return date(next_year, next_zero_based_month + 1, 1) - timedelta(days=1)


def _calendar_windows(today: date, days: int = CALENDAR_DAYS) -> list[tuple[date, date]]:
    """화면과 같은 3개월 단위로, 정확히 days일 요청 창을 만든다."""
    if days < 1:
        raise ValueError("calendar days는 1 이상이어야 한다")
    horizon = today + timedelta(days=days - 1)
    windows: list[tuple[date, date]] = []
    start = today
    while start <= horizon:
        end = min(_month_end(start, CALENDAR_MONTHS_PER_REQUEST - 1), horizon)
        windows.append((start, end))
        start = end + timedelta(days=1)
    return windows


class EastarJetAdapter(ChromeAdapter):
    """이스타항공 한국 POS/KRW 한국발 일본 왕복 달력 수집기."""

    carrier = "ZE"
    parser_version = "eastarjet-calendar-1"
    primary_endpoint = "calendar_rt"

    label = "이스타항공"
    booking_url = BOOKING_URL

    def __init__(
        self,
        *,
        profile_dir: Path | str | None = DEFAULT_PROFILE,
        channel: str = "chrome",
        timeout_ms: int = 30_000,
        calendar_days: int = CALENDAR_DAYS,
    ):
        super().__init__(profile_dir=profile_dir, channel=channel, timeout_ms=timeout_ms)
        self.calendar_days = calendar_days
        self._api_session_ready = False

    def _ready_locator(self, page: Page):
        return page.get_by_role("tab", name="왕복", exact=True)

    # ------------------------------------------------------------------
    # 예약 API 세션 / 노선 발견
    # ------------------------------------------------------------------

    @staticmethod
    def _decode_api_result(result: dict, *, label: str) -> dict:
        if not isinstance(result, dict):
            raise AdapterError(f"이스타항공 {label} 브라우저 응답이 객체가 아니다")
        status = result.get("status")
        text = result.get("text")
        if not isinstance(status, int) or not isinstance(text, str):
            raise AdapterError(f"이스타항공 {label} 응답 메타데이터가 없다")
        if status in (403, 429) or looks_like_challenge(text):
            raise BotChallengeError(
                f"이스타항공 {label}: HTTP {status} 차단/확인 화면; 중단"
            )
        if status != 200:
            raise AdapterError(f"이스타항공 {label}: HTTP {status}")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AdapterError(f"이스타항공 {label} 응답이 JSON이 아니다") from exc
        if not isinstance(payload, dict):
            raise AdapterError(f"이스타항공 {label} JSON 최상위가 객체가 아니다")
        return payload

    def _browser_get(self, page: Page, url: str, *, label: str) -> dict:
        try:
            result = page.evaluate(
                """async url => {
                    const response = await fetch(url, {
                        method: 'GET', credentials: 'include', cache: 'no-store'
                    });
                    return {status: response.status, text: await response.text()};
                }""",
                url,
            )
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            raise AdapterError(f"이스타항공 {label} 요청 실패: {exc}") from exc
        return self._decode_api_result(result, label=label)

    def _ensure_api_session(self, page: Page) -> None:
        if (
            self._api_session_ready
            and self._session is not None
            and self._session.is_open()
        ):
            return
        payload = self._browser_get(page, SESSION_URL, label="세션 생성")
        try:
            data = payload["data"]
            token = data["sessionXsessionId"]
            jsession_id = data["jsessionId"]
        except (KeyError, TypeError) as exc:
            raise AdapterError("이스타항공 세션 생성 응답 구조가 바뀌었다") from exc
        if (
            "errors" not in payload
            or payload["errors"] is not None
            or not isinstance(token, str)
            or not token
            or not isinstance(jsession_id, str)
            or not jsession_id
        ):
            raise AdapterError("이스타항공 세션 생성 응답이 성공이 아니다")
        self._api_session_ready = True

    @staticmethod
    def _route_records(payload: dict, *, label: str) -> list[dict]:
        if "errors" not in payload or payload["errors"] is not None:
            raise AdapterError(f"이스타항공 {label} errors={payload.get('errors')!r}")
        records = payload.get("data")
        if not isinstance(records, list) or not records:
            raise AdapterError(f"이스타항공 {label} data가 비었거나 배열이 아니다")
        for index, item in enumerate(records):
            if not isinstance(item, dict):
                raise AdapterError(f"이스타항공 {label} item[{index}]가 객체가 아니다")
            station = item.get("stationCode")
            country = item.get("countryCode")
            currency = item.get("currencyCode")
            if (
                not isinstance(station, str)
                or len(station) != 3
                or station != station.upper()
                or not isinstance(country, str)
                or len(country) != 2
                or not isinstance(currency, str)
                or len(currency) != 3
            ):
                raise AdapterError(
                    f"이스타항공 {label} item[{index}] 공항/국가/통화 필드가 다르다"
                )
        return records

    def routes(self) -> list[Route]:
        """공식 예약 API에서 실제 왕복 가능한 한국발 일본 노선을 찾는다."""
        if self._routes is not None:
            return list(self._routes)

        page = self._ensure_page()
        self._ensure_api_session(page)
        departures = self._route_records(
            self._browser_get(page, DEPARTURE_ROUTE_URL, label="출발 공항"),
            label="출발 공항",
        )
        korean = [
            item
            for item in departures
            if item["countryCode"] == "KR"
            and item["stationCode"] not in AGGREGATE_STATIONS
        ]
        if not korean:
            raise AdapterError("이스타항공 출발 공항 응답에 실제 한국 공항이 없다")

        outward: dict[str, list[dict]] = {}
        japan_codes: set[str] = set()
        for origin_item in korean:
            origin = origin_item["stationCode"]
            arrivals = self._route_records(
                self._browser_get(
                    page, f"{ARRIVAL_ROUTE_ROOT}/{origin}",
                    label=f"{origin} 도착 공항",
                ),
                label=f"{origin} 도착 공항",
            )
            japan = [
                item
                for item in arrivals
                if item["countryCode"] == "JP"
                and item["stationCode"] not in AGGREGATE_STATIONS
            ]
            outward[origin] = japan
            japan_codes.update(item["stationCode"] for item in japan)
            if japan:
                self._airport_rows[origin] = {
                    "iata": origin,
                    "country": origin_item["countryCode"],
                }
                for item in japan:
                    self._airport_rows[item["stationCode"]] = {
                        "iata": item["stationCode"],
                        "country": item["countryCode"],
                    }

        # 왕복 수집기이므로 일본발 귀국편도 도착 목록에 실제로 있어야 한다.
        reverse_destinations: dict[str, set[str]] = {}
        for japanese_origin in sorted(japan_codes):
            arrivals = self._route_records(
                self._browser_get(
                    page, f"{ARRIVAL_ROUTE_ROOT}/{japanese_origin}",
                    label=f"{japanese_origin} 도착 공항",
                ),
                label=f"{japanese_origin} 도착 공항",
            )
            reverse_destinations[japanese_origin] = {
                item["stationCode"]
                for item in arrivals
                if item["countryCode"] == "KR"
                and item["stationCode"] not in AGGREGATE_STATIONS
            }

        routes = [
            Route(self.carrier, origin, item["stationCode"])
            for origin, japan in outward.items()
            for item in japan
            if origin in reverse_destinations.get(item["stationCode"], set())
        ]
        if not routes:
            raise AdapterError("이스타항공 응답에서 한국발 일본 왕복 노선을 찾지 못했다")
        self._routes = sorted(set(routes), key=lambda route: (route.origin, route.destination))
        return list(self._routes)

    # ------------------------------------------------------------------
    # 달력 fetch
    # ------------------------------------------------------------------

    def fetch(self, o: str, d: str, trip_type: str, pos: str) -> list[RawCapture]:
        require_supported(self, o, d, trip_type, pos, label=self.label)

        page = self._ensure_page()
        self._ensure_api_session(page)
        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        captures: list[RawCapture] = []
        for window_from, window_to in _calendar_windows(today, self.calendar_days):
            capture = self._request_capture(page, o, d, window_from, window_to)
            captures.append(capture)
            body_text = (
                capture.body.decode("utf-8", "ignore") if capture.body else ""
            )
            if (
                capture.body is None
                or capture.http_status != 200
                or looks_like_challenge(body_text)
            ):
                break
        return captures

    def _request_capture(
        self, page: Page, o: str, d: str, window_from: date, window_to: date
    ) -> RawCapture:
        request = {
            "arrvStationCode": d,
            "deptStationCode": o,
            "currency": "KRW",
            "startDate": window_from.isoformat(),
            "endDate": window_to.isoformat(),
        }
        request_body = json.dumps(request, ensure_ascii=False, separators=(",", ":"))
        common = capture_fields(
            self,
            endpoint="calendar_rt",
            request_url=FARE_URL,
            request_method="POST",
            request_body=request_body,
            o=o,
            d=d,
            date_from=window_from,
            date_to=window_to,
        )
        try:
            with page.expect_response(
                lambda response: response.url == FARE_URL
                and response.request.method == "POST",
                timeout=self.timeout_ms,
            ) as response_info:
                page.evaluate(
                    """args => {
                        fetch(args.url, {
                            method: 'POST',
                            credentials: 'include',
                            cache: 'no-store',
                            headers: {'Content-Type': 'application/json'},
                            body: args.body
                        }).catch(() => {});
                    }""",
                    {"url": FARE_URL, "body": request_body},
                )
            response = response_info.value
            actual_body = response.request.post_data
            if actual_body != request_body:
                raise AdapterError(
                    "이스타항공 달력 실제 POST 본문이 보낸 값과 다르다"
                )
            return RawCapture(
                **common,
                http_status=response.status,
                content_type=response.headers.get("content-type"),
                body=response.body(),
            )
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            return RawCapture(
                **common, transport_error=f"{type(exc).__name__}: {exc}"
            )

    def capture_directions(self, cap: RawCapture) -> list[tuple[str, str]]:
        return [
            (cap.req_origin, cap.req_destination),
            (cap.req_destination, cap.req_origin),
        ]

    # ------------------------------------------------------------------
    # 순수 parse
    # ------------------------------------------------------------------

    @staticmethod
    def _integer_amount(value, *, label: str, allow_zero: bool = False) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise NonIntegerAmountError(f"이스타항공 {label}={value!r} (수가 아니다)")
        if value != int(value):
            raise NonIntegerAmountError(
                f"이스타항공 {label}={value!r} (통화 최소 단위 정수가 아니다)"
            )
        amount = int(value)
        if amount < 0 or (amount == 0 and not allow_zero):
            raise ParseError(f"이스타항공 {label}={amount} (양수여야 한다)")
        return amount

    @staticmethod
    def _request_window(cap: RawCapture) -> tuple[date, date]:
        if not isinstance(cap.request_body, str):
            raise ParseError("이스타항공 달력 실제 POST 본문이 없다")
        try:
            request = json.loads(cap.request_body)
            window_from = date.fromisoformat(cap.req_date_from)
            window_to = date.fromisoformat(cap.req_date_to)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ParseError("이스타항공 달력 요청 날짜/POST 본문이 잘못됐다") from exc
        expected = {
            "arrvStationCode": cap.req_destination,
            "deptStationCode": cap.req_origin,
            "currency": cap.req_currency,
            "startDate": cap.req_date_from,
            "endDate": cap.req_date_to,
        }
        if request != expected:
            raise ParseError(
                f"이스타항공 달력 요청 req != wire: 요청={expected}, wire={request}"
            )
        if window_to < window_from:
            raise ParseError("이스타항공 달력 요청 종료일이 시작일보다 빠르다")
        return window_from, window_to

    def parse(self, cap: RawCapture) -> list[PriceObs]:
        assert_parsable(cap, {"calendar_rt"}, label=self.label)
        if cap.req_trip_type != "RT" or cap.req_pos != "KOR" or cap.req_currency != "KRW":
            raise ParseError("이스타항공 파서가 지원하지 않는 요청 축이다")
        window_from, window_to = self._request_window(cap)

        try:
            payload = json.loads(cap.body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ParseError("이스타항공 달력 응답이 JSON이 아니다") from exc
        if (
            not isinstance(payload, dict)
            or "errors" not in payload
            or payload["errors"] is not None
        ):
            errors = payload.get("errors") if isinstance(payload, dict) else None
            raise ParseError(f"이스타항공 달력 최상위/오류 필드가 다르다: errors={errors!r}")
        values = payload.get("data")
        if not isinstance(values, list):
            raise ParseError("이스타항공 달력 data가 배열이 아니다")
        if not values:
            # 이 API는 빈 배열만으로 "비운항"과 "운항하지만 이 기간에 표시할
            # 최저가 없음"을 구분해 주지 않는다. 근거가 없으므로 fail-closed다.
            raise ParseError(
                f"{cap.req_origin}<->{cap.req_destination} "
                f"{cap.req_date_from}..{cap.req_date_to}: data=[] "
                "(미운항 판정 근거 없음)"
            )

        expected = {
            "OUT": (cap.req_origin, cap.req_destination, "RT_OUT"),
            "IN": (cap.req_destination, cap.req_origin, "RT_IN"),
        }
        priced: dict[tuple[str, str], tuple[int, dict]] = {}
        seen_steps: set[str] = set()
        latest = window_to
        for index, item in enumerate(values):
            if not isinstance(item, dict):
                raise ParseError(f"이스타항공 달력 item[{index}]가 객체가 아니다")
            step = item.get("step")
            if step not in expected:
                raise ParseError(f"이스타항공 달력 item[{index}] step={step!r}")
            origin, destination, _ = expected[step]
            wire = (item.get("deptStation"), item.get("arrvStation"))
            if wire != (origin, destination):
                raise ParseError(
                    f"이스타항공 달력 req != wire: 요청={(origin, destination)}, wire={wire}"
                )
            if item.get("currency") != cap.req_currency:
                raise ParseError(
                    f"이스타항공 달력 item[{index}] currency={item.get('currency')!r}"
                )

            raw_date = item.get("calendarDay")
            if not isinstance(raw_date, str) or not _DATE_KEY.fullmatch(raw_date):
                raise ParseError(f"이스타항공 달력 item[{index}] 날짜={raw_date!r}")
            try:
                travel_day = date.fromisoformat(raw_date)
            except ValueError as exc:
                raise ParseError(
                    f"이스타항공 달력 item[{index}] 잘못된 날짜={raw_date!r}"
                ) from exc
            if travel_day < window_from:
                raise ParseError(
                    f"이스타항공 달력 날짜 {travel_day}가 요청 시작 {window_from}보다 앞이다"
                )
            if travel_day > window_to + timedelta(days=MAX_CALENDAR_OVERFLOW_DAYS):
                raise ParseError(
                    f"이스타항공 달력 날짜 {travel_day}가 요청 종료 {window_to}에서 "
                    f"{MAX_CALENDAR_OVERFLOW_DAYS}일보다 더 넘친다"
                )
            raw_month = item.get("calendarMonth")
            if (
                not isinstance(raw_month, str)
                or not _MONTH_KEY.fullmatch(raw_month)
                or raw_month != raw_date[:7].replace("-", "")
            ):
                raise ParseError(
                    f"이스타항공 달력 item[{index}] calendarMonth={raw_month!r}"
                )

            product_class = item.get("productClass")
            if not isinstance(product_class, str) or not product_class:
                raise ParseError(
                    f"이스타항공 달력 item[{index}] productClass={product_class!r}"
                )
            category = _FARE_CATEGORIES.get(product_class[-1])
            if category is None:
                raise ParseError(
                    f"이스타항공 달력 item[{index}] 모르는 productClass={product_class!r}"
                )
            amount = self._integer_amount(item.get("amount"), label=f"item[{index}] amount")
            limit_amount = self._integer_amount(
                item.get("limitAmount"),
                label=f"item[{index}] limitAmount",
                allow_zero=True,
            )
            key = (step, raw_date)
            if key in priced:
                raise ParseError(f"이스타항공 달력 중복 step/날짜={key}")
            priced[key] = (
                amount,
                {
                    "productClass": product_class,
                    "fareCategory": category,
                    "limitAmount": limit_amount,
                },
            )
            seen_steps.add(step)
            latest = max(latest, travel_day)

        if seen_steps != set(expected):
            raise ParseError(
                f"이스타항공 달력 왕복 방향이 불완전하다: steps={sorted(seen_steps)}"
            )

        rows: list[PriceObs] = []
        current = window_from
        while current <= latest:
            raw_date = current.isoformat()
            for step, (origin, destination, row_trip_type) in expected.items():
                value = priced.get((step, raw_date))
                rows.append(
                    PriceObs(
                        carrier=self.carrier,
                        origin=origin,
                        destination=destination,
                        travel_date=raw_date,
                        trip_type=row_trip_type,
                        point_of_sale=cap.req_pos,
                        currency=cap.req_currency,
                        price_kind="calendar",
                        amount=value[0] if value else None,
                        extras=value[1] if value else {"absent_from_calendar": True},
                    )
                )
            current += timedelta(days=1)
        return rows
