"""피치항공(MM) 한국발 일본 왕복 달력 어댑터.

예약 사이트의 날짜별 최저가 API(``GET /kr/flight_search/lowest_prices``)를 한
달씩, 방향별로 부른다. 2026-12-24 실제 화면·응답에서 확인한 계약은 다음과 같다.

* 노선표와 공항 정보는 예약 첫 화면의 ``window.__PEACH_DATA__``에 있다.
* **통화는 URL이 아니라 세션이 정한다.** 같은 달력 URL이 한국발로 검색한
  세션에서는 원화, 일본발 세션에서는 엔화를 주고 응답에는 통화가 없다. 그래서
  노선마다 한국발 왕복을 먼저 검색해 ``mainCurrencyCode``를 재고, 그 값을
  관측 통화로 쓴다. 검색한 날의 운임과 달력 값이 같은 크기인지도 parse에서
  다시 본다(원/엔은 8배 넘게 다르다).
* 검색하지 않은 세션이나 두 달짜리 요청은 HTTP 200 오류 화면으로 간다. 긴
  요청 뒤에는 그 세션의 정상 요청도 실패한다.
* **달력 가격은 세금과 발권 수수료를 뺀 운임이다.** ``amount``는 다른 항공사와
  맞추려고 ``운임 + 세금 + Minimum 발권 수수료``로 만들고 셋을 extras에 남긴다.
* 세금은 출발 공항마다 고정이다. 일본 공항은 엔화 금액이 고정이고, 원화로는
  항목마다 환율을 곱해 100원 단위로 올린 값이다. 표본이 이 계산과 다르면
  중단한다.
* 발권 수수료는 Minimum에만 붙는다(구간당 7,000원). 달력은 그날 최저가가 어느
  운임인지 알려 주지 않으므로 Minimum으로 본다. Minimum이 매진된 날은 실제보다
  7,000원 높게 잡힌다.
* ``isFullSeat: true``는 매진, 미운항, 판매 전을 구분하지 않는다. 한 달이 전부
  그러면 미운항이 아니라 :class:`NoFareError`다.
* 응답에 노선이 없어서 ``req != wire``는 요청 URL로만 확인할 수 있다.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import (
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
)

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

log = logging.getLogger("ftd.peach")

ROOT_URL = "https://booking.flypeach.com/kr"
SEARCH_URL = f"{ROOT_URL}/getsearch"
FARE_URL = f"{ROOT_URL}/flight_search/lowest_prices"
DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "data" / "peach-browser"
CALENDAR_DAYS = 180
#: 한 노선 안에서 요청 사이에 쉬는 시간(초).
REQUEST_PAUSE_S = 3.0
#: 검색 화면에 데이터가 실리기를 기다리는 최대 시간.
SEARCH_DATA_TIMEOUT_MS = 10_000
#: 표본 왕복의 (가는 날, 오는 날)을 오늘부터 센 날수. 앞이 비면 다음을 본다.
SAMPLE_OFFSETS = ((45, 48), (24, 27), (66, 69))

#: 구간당 발권 수수료. Minimum에만 붙고 Standard/Standard Plus는 0이다.
TICKETING_FEE = {"KRW": 7000}
_TOURIST_TAX = "INTERNATIONAL TOURIST TAX"
#: 한국 출발 세금(원). 날짜와 편에 상관없이 같았다.
KRW_TAXES = {
    "ICN": {"INTERNATIONAL PASSENGER SERVICE CHARGE(ICN/AD)": 24000},
    "GMP": {"INTERNATIONAL PASSENGER SERVICE CHARGE(GMP/AD)": 24000},
}
#: 일본 출발 세금(엔). 원화 세션에서는 항목별로 환산해 100원 단위로 올린다.
JPY_TAXES = {
    "KIX": {
        "PASSENGER SECURITY SERVICE CHARGE(KIX)": 320,
        "PASSENGER SERVICE FACILITIES CHARGE(KIX/INT)": 1250,
        _TOURIST_TAX: 3000,
    },
    "NRT": {
        "PASSENGER SERVICE FACILITIES CHARGE(NRT/INT/AD)": 2460,
        "PASSENGER SECURITY SERVICE CHARGE(NRT)": 700,
        _TOURIST_TAX: 3000,
    },
    "HND": {"PASSENGER SERVICE FACILITIES CHARGE(HND/AD)": 2950, _TOURIST_TAX: 3000},
    "NGO": {
        "PASSENGER SECURITY SERVICE CHARGE(NGO)": 580,
        "PASSENGER SERVICE FACILITIES CHARGE(NGO/INT/AD)": 3000,
        _TOURIST_TAX: 3000,
    },
}
KRW_ROUNDING = 100
#: 원/엔 환율로 볼 수 있는 범위. 벗어나면 환산이 아니라 다른 값으로 본다.
KRW_PER_JPY = (Fraction(5), Fraction(15))
_ERROR_TITLE = "진행이 중단되었습니다"


@dataclass(frozen=True)
class LegSample:
    """검색 결과 한 방향에서 잰 값. 달력 응답에 없는 축을 채운다."""

    currency: str
    tax: int
    fee: int
    day: str        # 표본 출발일
    fare: int       # 그날 가장 싼 운임(세금·수수료 제외)

    def fragment(self) -> str:
        return urlencode({
            "currency": self.currency, "tax": self.tax, "fee": self.fee,
            "sample_date": self.day, "sample_fare": self.fare,
        })


def _integer(value, label: str) -> int:
    """``"121800.0"`` 같은 금액 문자열을 정수로 바꾼다. 소수부가 있으면 중단."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ParseError(f"피치항공 {label}={value!r} (금액이 아니다)")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ParseError(f"피치항공 {label}={value!r} (금액이 아니다)") from exc
    if not number.is_finite() or number < 0:
        raise ParseError(f"피치항공 {label}={value!r} (0 이상이어야 한다)")
    if number != number.to_integral_value():
        raise NonIntegerAmountError(f"피치항공 {label}={value!r} (정수가 아니다)")
    return int(number)


def check_tax(origin: str, currency: str, details: list[dict]) -> int:
    """표본의 세금 항목이 고정표와 맞는지 보고 합계를 돌려준다. 다르면 중단."""
    if currency != "KRW":
        raise ParseError(f"피치항공 {origin} 출발 세금표에 {currency} 기준이 없다")
    actual: dict[str, int] = {}
    for item in details:
        name = item["name"]
        if name in actual:
            raise ParseError(f"피치항공 {origin} 세금 항목이 중복이다: {name}")
        actual[name] = _integer(item["amount"], f"{origin} {name}")

    if origin in KRW_TAXES:
        if actual != KRW_TAXES[origin]:
            raise ParseError(
                f"피치항공 {origin} 세금이 고정표와 다르다: "
                f"표={KRW_TAXES[origin]}, 표본={actual}"
            )
        return sum(actual.values())

    table = JPY_TAXES.get(origin)
    if table is None:
        raise ParseError(f"피치항공 {origin} 출발 세금이 고정표에 없다: 표본={actual}")
    if set(actual) != set(table):
        raise ParseError(
            f"피치항공 {origin} 세금 항목이 고정표와 다르다: 표={table}, 표본={actual}"
        )
    # 올림(엔 * 환율, 100원) = 원 을 모든 항목에서 만족하는 환율이 있어야 한다.
    # 항목마다 (원-100)/엔 < 환율 <= 원/엔 이다.
    low, high = KRW_PER_JPY
    for name, yen in table.items():
        won = actual[name]
        if won % KRW_ROUNDING:
            raise ParseError(f"피치항공 {origin} {name}={won} (100원 단위가 아니다)")
        low = max(low, Fraction(won - KRW_ROUNDING, yen))
        high = min(high, Fraction(won, yen))
    if low >= high:
        raise ParseError(
            f"피치항공 {origin} 세금이 엔화 고정액 환산과 맞지 않는다: "
            f"표={table}, 표본={actual}"
        )
    return sum(actual.values())


def read_samples(session: dict, o: str, d: str, out_day: date,
                 in_day: date) -> tuple[LegSample, LegSample] | None:
    """왕복 검색 결과에서 통화·세금·수수료를 잰다(순수함수).

    한 방향이라도 팔 수 있는 편이 없으면 None이다. 구조나 값이 계약과 다르면
    :class:`ParseError`로 중단한다.
    """
    try:
        currency = session["mainCurrencyCode"]
        results = session["flightSearchResults"]
        if not isinstance(currency, str) or len(currency) != 3:
            raise ParseError(f"피치항공 세션 통화={currency!r}")
        if len(results) != 2:
            raise ParseError(f"피치항공 왕복 검색 결과가 {len(results)}방향이다")
        samples = []
        for flights, origin, destination, day in (
            (results[0], o, d, out_day), (results[1], d, o, in_day),
        ):
            fares: list[int] = []
            taxes: set[int] = set()
            for flight in flights:
                wire = (flight["originAirportCode"], flight["destinationAirportCode"])
                if wire != (origin, destination):
                    raise ParseError(
                        f"피치항공 검색 req != wire: 요청={(origin, destination)}, wire={wire}"
                    )
                if flight["departureTime"][:10] != day.strftime("%Y/%m/%d"):
                    raise ParseError(
                        f"피치항공 검색 날짜가 다르다: 요청={day}, "
                        f"응답={flight['departureTime']}"
                    )
                tax = check_tax(origin, currency, flight["taxAdultDetails"])
                if tax != _integer(flight["taxAdult"], "taxAdult"):
                    raise ParseError(f"피치항공 {origin} 세금 항목 합이 taxAdult와 다르다")
                taxes.add(tax)
                for kind, fare in flight["fares"].items():
                    if fare is None:
                        continue
                    expected = TICKETING_FEE[currency] if kind == "minimum" else 0
                    fee = _integer(fare["ticketingFee"], "ticketingFee")
                    if fee != expected:
                        raise ParseError(
                            f"피치항공 {kind} 발권 수수료가 고정값과 다르다: "
                            f"표={expected}, 표본={fee}"
                        )
                    fares.append(_integer(fare["fare"], "fare"))
            if not fares:
                return None
            if len(taxes) != 1:
                raise ParseError(f"피치항공 {origin} 세금이 편마다 다르다: {sorted(taxes)}")
            samples.append(LegSample(
                currency, taxes.pop(), TICKETING_FEE[currency], day.isoformat(), min(fares)
            ))
    except (KeyError, TypeError, AttributeError) as exc:
        raise ParseError(f"피치항공 검색 결과 구조가 바뀌었다: {exc!r}") from exc
    return samples[0], samples[1]


def offered_from_session(session: dict, carrier: str = "MM") -> tuple[list[Route], dict]:
    """첫 화면 데이터에서 한국→일본 노선과 공항을 뽑는다(순수함수)."""
    try:
        info = {item["code"]: item for item in session["airportInfos"]}
        routes: list[Route] = []
        airports: dict[str, dict] = {}
        for origin, destinations in sorted(session["selectableAirports"].items()):
            if info[origin]["country"] != "KR":
                continue
            for destination in destinations:
                if info[destination]["country"] != "JP":
                    continue
                routes.append(Route(carrier, origin, destination))
                for code in (origin, destination):
                    airports[code] = {
                        "iata": code, "name": info[code]["name"],
                        "country": info[code]["country"],
                    }
    except (KeyError, TypeError, AttributeError) as exc:
        raise AdapterError(f"피치항공 노선 데이터 구조가 바뀌었다: {exc!r}") from exc
    return routes, airports


def month_windows(today: date, days: int = CALENDAR_DAYS) -> list[tuple[date, date]]:
    """오늘부터 days일을 달력 월 단위로 자른다. 두 달을 넘는 요청은 거절된다."""
    if days < 1:
        raise ValueError("calendar days는 1 이상이어야 한다")
    horizon = today + timedelta(days=days - 1)
    windows = []
    start = today
    while start <= horizon:
        next_month = (start.replace(day=1) + timedelta(days=32)).replace(day=1)
        end = min(next_month - timedelta(days=1), horizon)
        windows.append((start, end))
        start = end + timedelta(days=1)
    return windows


class PeachAdapter(ChromeAdapter):
    """피치항공 한국 POS 한국발 일본 왕복 달력 수집기."""

    carrier = "MM"
    parser_version = "peach-calendar-1"

    label = "피치항공"
    booking_url = ROOT_URL
    # 모든 예약 화면에 reCAPTCHA v3 배지가 붙어 있다. 확인 화면이 아니다.
    passive_recaptcha = True

    def __init__(self, *, profile_dir: Path | str | None = DEFAULT_PROFILE,
                 channel: str = "chrome", timeout_ms: int = 30_000,
                 calendar_days: int = CALENDAR_DAYS,
                 request_pause_s: float = REQUEST_PAUSE_S):
        super().__init__(profile_dir=profile_dir, channel=channel, timeout_ms=timeout_ms)
        self.calendar_days = calendar_days
        self.request_pause_s = request_pause_s

    def _ready_locator(self, page: Page):
        return page.get_by_text("출발지", exact=True).first

    # ------------------------------------------------------------------
    # 노선 조사 / 세션 표본
    # ------------------------------------------------------------------

    def _discover_offered_routes(self) -> list[Route]:
        session = self._ensure_page().evaluate(
            "() => window.__PEACH_DATA__ && window.__PEACH_DATA__.session"
        )
        if not isinstance(session, dict):
            raise AdapterError("피치항공 예약 첫 화면에 노선 데이터가 없다")
        routes, airports = offered_from_session(session, self.carrier)
        self._airport_rows.update(airports)
        return routes

    def _search(self, page: Page, o: str, d: str, out_day: date, in_day: date) -> dict:
        """공식 홈페이지 검색 폼과 같은 주소로 왕복을 검색하고 세션을 읽는다."""
        query = [{
            "departure_date": out_day.strftime("%Y/%m/%d"), "departure_airport_code": o,
            "return_date": in_day.strftime("%Y/%m/%d"), "arrival_airport_code": d,
            "is_return": True, "adult_count": 1, "child_count": 0, "infant_count": 0,
            "s": "static_search",
        }]
        url = f"{SEARCH_URL}?s={quote(json.dumps(query, separators=(',', ':')), safe='')}"
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            # 2026-12-24 첫 정식 수집에서 HTTP 200인데 제목과 데이터가 빈 화면을 한
            # 번 받았다(재현 안 됨). 다시 요청하지 않고 잠시 기다려만 본다.
            try:
                page.wait_for_function(
                    "() => window.__PEACH_DATA__ && window.__PEACH_DATA__.session",
                    timeout=SEARCH_DATA_TIMEOUT_MS,
                )
            except PlaywrightTimeoutError:
                pass
            session = page.evaluate(
                "() => window.__PEACH_DATA__ && window.__PEACH_DATA__.session"
            )
            title = page.title()
            html = "" if isinstance(session, dict) else page.content()
        except PlaywrightError as exc:
            raise AdapterError(f"피치항공 {o}->{d} 표본 검색 실패: {exc}") from exc
        status = response.status if response is not None else None
        if status in (403, 429):
            raise BotChallengeError(f"피치항공 검색: HTTP {status} 차단 화면; 중단")
        if status != 200 or not isinstance(session, dict):
            raise AdapterError(
                f"피치항공 {o}->{d} 표본 검색 화면이 아니다: HTTP {status}, "
                f"제목={title!r}, 본문 {len(html)}자={html[:500]!r}"
            )
        return session

    def _measure(self, page: Page, o: str, d: str, today: date):
        for out_offset, in_offset in SAMPLE_OFFSETS:
            time.sleep(self.request_pause_s)
            out_day = today + timedelta(days=out_offset)
            in_day = today + timedelta(days=in_offset)
            samples = read_samples(
                self._search(page, o, d, out_day, in_day), o, d, out_day, in_day
            )
            if samples is not None:
                log.info("피치항공 %s->%s 표본: %s", o, d, samples)
                return samples
        raise AdapterError(
            f"피치항공 {o}->{d} 표본 날짜에 파는 편이 없어 통화와 세금을 잴 수 없다"
        )

    # ------------------------------------------------------------------
    # 달력 fetch
    # ------------------------------------------------------------------

    def fetch(self, o: str, d: str, trip_type: str, pos: str) -> list[RawCapture]:
        require_supported(self, o, d, trip_type, pos, label=self.label)
        page = self._ensure_page()
        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        out_sample, in_sample = self._measure(page, o, d, today)

        requests = [
            (origin, destination, sample, start, end)
            for origin, destination, sample in ((o, d, out_sample), (d, o, in_sample))
            for start, end in month_windows(today, self.calendar_days)
        ]
        # 표본 날짜가 든 달을 먼저 받는다. 통화가 어긋났으면 그 달의 parse가
        # 실패해서 나머지 달이 저장되기 전에 노선이 중단된다.
        requests.sort(key=lambda r: not r[3].isoformat() <= r[2].day <= r[4].isoformat())
        captures = []
        for origin, destination, sample, start, end in requests:
            time.sleep(self.request_pause_s)
            capture = self._request_capture(page, origin, destination, sample, start, end)
            captures.append(capture)
            if (capture.http_status != 200
                    or "json" not in (capture.content_type or "").lower()):
                break   # 세션이 깨지면 뒤 요청도 전부 실패한다
        return captures

    def _request_capture(self, page: Page, o: str, d: str, sample: LegSample,
                         start: date, end: date) -> RawCapture:
        wire_url = f"{FARE_URL}?" + urlencode({
            "departure_airport": o, "arrival_airport": d,
            "start_date": start.isoformat(), "end_date": end.isoformat(),
        })
        common = capture_fields(
            self, endpoint="calendar_rt",
            # '#' 뒤는 전송되지 않는다. 응답에 없는 세션 통화·세금·수수료 표본을
            # 원본 옆에 남겨 재파싱할 수 있게 한다.
            request_url=f"{wire_url}#{sample.fragment()}",
            o=o, d=d, date_from=start, date_to=end, currency=sample.currency,
        )
        try:
            # ``request_in_page``는 쓰지 않는다. 이 사이트에서는 페이지가 본문을
            # 읽지 않으면 Response.body()가 끝나지 않는다(2026-12-24 실측).
            result = page.evaluate(
                """async ({url, timeout}) => {
                    const abort = new AbortController();
                    const timer = setTimeout(() => abort.abort(), timeout);
                    try {
                        const r = await fetch(url, {signal: abort.signal});
                        const bytes = new Uint8Array(await r.arrayBuffer());
                        let text = '';
                        for (const b of bytes) text += String.fromCharCode(b);
                        return {status: r.status, type: r.headers.get('content-type'),
                                body: btoa(text)};
                    } finally { clearTimeout(timer); }
                }""",
                {"url": wire_url, "timeout": self.timeout_ms},
            )
        except PlaywrightError as exc:
            return RawCapture(**common, transport_error=f"{type(exc).__name__}: {exc}")
        return RawCapture(
            **common, http_status=result["status"], content_type=result["type"],
            body=base64.b64decode(result["body"]),
        )

    # ------------------------------------------------------------------
    # 순수 parse
    # ------------------------------------------------------------------

    @staticmethod
    def _request_context(cap: RawCapture) -> tuple[date, date, LegSample]:
        """요청 URL이 요청 축과 같은지 보고 표본을 되읽는다."""
        parts = urlsplit(cap.request_url)
        try:
            wire = dict(parse_qsl(parts.query, strict_parsing=True))
            context = dict(parse_qsl(parts.fragment, strict_parsing=True))
            sample = LegSample(
                context["currency"], int(context["tax"]), int(context["fee"]),
                date.fromisoformat(context["sample_date"]).isoformat(),
                int(context["sample_fare"]),
            )
            start = date.fromisoformat(cap.req_date_from)
            end = date.fromisoformat(cap.req_date_to)
        except (KeyError, ValueError) as exc:
            raise ParseError(f"피치항공 달력 요청 정보가 잘못됐다: {exc!r}") from exc
        expected = {
            "departure_airport": cap.req_origin, "arrival_airport": cap.req_destination,
            "start_date": cap.req_date_from, "end_date": cap.req_date_to,
        }
        if wire != expected:
            raise ParseError(f"피치항공 달력 req != wire: 요청={expected}, wire={wire}")
        if sample.currency != cap.req_currency:
            raise ParseError(
                f"피치항공 표본 통화 {sample.currency}가 요청 통화 {cap.req_currency}와 다르다"
            )
        if sample.tax <= 0 or sample.fee <= 0 or sample.fare <= 0 or end < start:
            raise ParseError("피치항공 달력 표본 금액이나 기간이 잘못됐다")
        return start, end, sample

    def parse(self, cap: RawCapture) -> list[PriceObs]:
        if (cap.body and cap.http_status == 200
                and _ERROR_TITLE in cap.body.decode("utf-8", "ignore")):
            raise ParseError("피치항공 달력 대신 오류 화면이 왔다(검색 세션이 없거나 깨졌다)")
        text = assert_parsable(cap, {"calendar_rt"}, label=self.label)
        if cap.req_trip_type != "RT" or cap.req_pos != "KOR":
            raise ParseError("피치항공 파서가 지원하지 않는 요청 축이다")
        start, end, sample = self._request_context(cap)
        # 수집은 한국발 왕복뿐이라 일본에서 출발하는 방향이 오는 편이다.
        trip_type = "RT_IN" if cap.req_origin in JPY_TAXES else "RT_OUT"
        try:
            values = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ParseError("피치항공 달력 응답이 JSON이 아니다") from exc
        if not isinstance(values, list) or not all(isinstance(v, dict) for v in values):
            raise ParseError("피치항공 달력이 날짜 객체의 배열이 아니다")
        days = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
        if [v.get("date") for v in values] != days:
            raise ParseError(
                f"피치항공 달력 날짜가 요청 {start}..{end}와 다르다: {len(values)}건"
            )

        rows = []
        for value in values:
            day, full, price = value["date"], value.get("isFullSeat"), value.get("price")
            if not isinstance(full, bool) or "price" not in value or full != (price is None):
                raise ParseError(f"피치항공 달력 {day}: isFullSeat={full!r}, price={price!r}")
            if full:
                amount, extras = None, {"isFullSeat": True}
            else:
                fare = _integer(price, f"{day} price")
                if fare == 0:
                    raise ParseError(f"피치항공 달력 {day} 운임이 0이다")
                if day == sample.day and not sample.fare / 2 < fare < sample.fare * 2:
                    raise ParseError(
                        f"피치항공 달력 {day} 운임 {fare}이 표본 {sample.fare}"
                        f"({sample.currency})과 크게 다르다. 통화가 바뀌었을 수 있다"
                    )
                amount = fare + sample.tax + sample.fee
                extras = {
                    "fareAmount": fare, "taxAmount": sample.tax,
                    "ticketingFee": sample.fee, "remains": value.get("remains"),
                }
            rows.append(PriceObs(
                carrier=self.carrier, origin=cap.req_origin,
                destination=cap.req_destination, travel_date=day, trip_type=trip_type,
                point_of_sale=cap.req_pos, currency=cap.req_currency,
                price_kind="calendar", amount=amount, extras=extras,
            ))
        if all(row.amount is None for row in rows):
            raise NoFareError(
                f"{cap.req_origin}->{cap.req_destination} {start}..{end}: "
                "전 날짜 isFullSeat (매진·미운항·판매 전 구분 불가)"
            )
        return rows
