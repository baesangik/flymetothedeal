"""트리니티항공 한국발 일본 왕복 달력 어댑터.

화면 표시 일반 Chrome으로 메인 예약 화면을 연다(:mod:`ftd.browser`). 수집 노선은
중앙 문서에서 읽고, 가격은 화면의
달력이 사용하는 ``POST /ajax/booking/getLowestFare`` 응답을 그대로 캡처한다.

2026-09-10 실제 화면과 ICN-KIX 응답에서 확인한 계약은 다음과 같다.

* 한 응답에 출국 ``OW``와 귀국 ``RT`` 날짜 맵이 함께 들어 있다.
* 맵 값은 ``|`` 구분 10필드이며 날짜, 실제 구간, 일반/비즈니스 매진 여부,
  일반/비즈니스 운항 여부, 운임, 세금 포함 총액, 운임종류 순서다.
* 화면은 8번째(0-based) 세금 포함 총액을 표시한다. 일반석이 매진이어도 운항 중인
  비즈니스석이 남아 있으면 같은 필드의 총액을 표시한다.
* **팔 수 있는 운임이 없는 날은 운임/총액이 0이고 운임종류가 빈 문자열이다.**
  실측 800행에서 총액이 있는 행은 전부 운임종류가 있었고, 총액 0인 행은 전부
  운임종류가 없었다. 매진 플래그와는 별개다 — ``soldOut=N``인데 총액 0인 행이
  있다(당일 출발분). 그래서 미판매 판정은 운임종류로 한다. 0원을 그대로 값으로
  쓰면 자연키가 같은 다른 날 가격과 섞이므로 ``amount``는 NULL이다.
* 응답의 ``OW``는 O->D ``RT_OUT``, ``RT``는 D->O ``RT_IN``이다. 상대편 날짜를
  포함하지 않으므로 pair_date/itinerary_key는 비워 둔다.
* 응답 서버의 날짜 경계가 한국 시간보다 늦게 넘어가 요청 시작일 바로 앞의
  날짜가 붙을 수 있다(2026-09-13 02:44 KST 실측에서 2026-09-12 한 날). 창 앞의
  날짜는 버리되, 창 안의 누락과 창 뒤의 초과 날짜는 계속 fail-closed한다.
  노선별 판매 종료일이 창 끝보다 이르면 응답은 거기서 끝나고, 그건 허용한다.
* 일반 request context에서 같은 POST를 재현하면 Akamai가 403을 반환했다. 따라서
  우회하지 않고 실제 페이지의 ``calendarLowestFareAppend``가 보내는 AJAX 응답을
  Playwright로 관찰한다.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from playwright.sync_api import (
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
)

from ftd.adapter import (
    AdapterError,
    NoServiceError,
    NonIntegerAmountError,
    ParseError,
    PriceObs,
    RawCapture,
    assert_parsable,
    capture_fields,
    require_supported,
)
from ftd.browser import (
    BotChallengeError,
    ChromeAdapter,
    UnsupportedRequest,
)

BOOKING_URL = "https://www.trinityairways.com/app/main#none"
FARE_URL = "https://www.trinityairways.com/ajax/booking/getLowestFare"
DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "data" / "trinity-browser"

_DATE_KEY = re.compile(r"\d{8}\Z")

__all__ = [
    "BotChallengeError",
    "TrinityAirwaysAdapter",
    "UnsupportedRequest",
    "BOOKING_URL",
    "FARE_URL",
]


def _compact_date(value: str, *, label: str) -> date:
    if not isinstance(value, str) or not _DATE_KEY.fullmatch(value):
        raise ParseError(f"트리니티 {label} 날짜={value!r}")
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError as exc:
        raise ParseError(f"트리니티 {label} 잘못된 날짜={value!r}") from exc


def _integer_amount(value: str, *, label: str) -> int:
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError) as exc:
        raise NonIntegerAmountError(f"트리니티 {label}={value!r} (수가 아니다)") from exc
    if not amount.is_finite() or amount != amount.to_integral_value():
        raise NonIntegerAmountError(
            f"트리니티 {label}={value!r} (통화 최소 단위 정수가 아니다)"
        )
    return int(amount)


class TrinityAirwaysAdapter(ChromeAdapter):
    """트리니티항공 한국 POS/KRW 한국발 일본 왕복 달력 수집기."""

    carrier = "TW"
    parser_version = "trinity-calendar-3"

    label = "트리니티항공"
    booking_url = BOOKING_URL

    def __init__(
        self,
        *,
        profile_dir: Path | str | None = DEFAULT_PROFILE,
        channel: str = "chrome",
        timeout_ms: int = 30_000,
    ):
        super().__init__(profile_dir=profile_dir, channel=channel, timeout_ms=timeout_ms)
        self._japan_date_to: date | None = None

    # ------------------------------------------------------------------
    # 정상 Chrome / 공항 메타데이터
    # ------------------------------------------------------------------

    def _ready_locator(self, page: Page):
        return page.locator("#btn_search_rt").filter(visible=True)

    @staticmethod
    def _airport_config(page: Page) -> dict:
        scripts = page.locator("script:not([src])").all_text_contents()
        source = next(
            (text for text in scripts if "AirportLayerUtil.init(" in text), None
        )
        if source is None:
            raise AdapterError("페이지에서 AirportLayerUtil 초기화 데이터를 찾지 못했다")
        marker = "AirportLayerUtil.init("
        start = source.index(marker) + len(marker)
        end = source.find(");", start)
        if end < 0:
            raise AdapterError("AirportLayerUtil 초기화 데이터 끝을 찾지 못했다")
        try:
            config = json.loads(source[start:end])
        except json.JSONDecodeError as exc:
            raise AdapterError("AirportLayerUtil 초기화 데이터가 JSON이 아니다") from exc
        if not isinstance(config, dict) or config.get("success") is not True:
            raise AdapterError("AirportLayerUtil 초기화 응답이 성공이 아니다")
        return config

    def _load_airport_rows(self) -> None:
        """페이지 초기화 응답에서 공항 메타데이터와 판매 종료일을 읽는다.

        수집 대상 노선 자체는 중앙 문서에서 읽는다.
        """
        config = self._airport_config(self._ensure_page())
        try:
            data = config["data"]
            departures = json.loads(data["deptAirportInfo"])
            arrivals = json.loads(data["arriAirportInfo"])
            horizon = json.loads(data["contiFareSearchAvailDateList"])["JAP"]
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise AdapterError("트리니티 공항/노선 초기화 구조가 바뀌었다") from exc
        if not isinstance(departures, dict) or not isinstance(arrivals, dict):
            raise AdapterError("트리니티 공항/노선 목록이 객체가 아니다")

        try:
            korean = {item["deptAirportCode"] for item in departures["SKR"]}
            japanese = {item["deptAirportCode"] for item in departures["JAP"]}
        except (KeyError, TypeError) as exc:
            raise AdapterError("트리니티 한일 공항 목록 구조가 바뀌었다") from exc

        records: list[dict] = []
        try:
            for continent in arrivals.values():
                for route_rows in continent.values():
                    records.extend(route_rows)
        except (AttributeError, TypeError) as exc:
            raise AdapterError("트리니티 도착 노선 목록 구조가 바뀌었다") from exc

        direct_hp: dict[tuple[str, str], dict] = {}
        for item in records:
            if not isinstance(item, dict):
                raise AdapterError("트리니티 도착 노선 행이 객체가 아니다")
            sites = str(item.get("siteDiv", "")).split("|")
            trips = str(item.get("tripDiv", "")).split("|")
            if (
                "HP" in sites
                and "OW" in trips
                and item.get("transitFltYn") == "N"
            ):
                key = (item.get("deptAirportCode"), item.get("arriAirportCode"))
                if not all(isinstance(code, str) for code in key):
                    raise AdapterError("트리니티 도착 노선 공항 코드가 없다")
                direct_hp[key] = item

        for route in self.routes():
            o, d = route.origin, route.destination
            item = direct_hp.get((o, d))
            if o not in korean or d not in japanese or item is None:
                raise AdapterError(
                    f"트리니티 공항 응답에 중앙 노선 {o}->{d}의 공항 정보가 없다"
                )
            self._airport_rows[o] = {
                "iata": o,
                "name": item.get("deptAirportName"),
                "country": "KR",
            }
            self._airport_rows[d] = {
                "iata": d,
                "name": item.get("arriAirportName"),
                "country": "JP",
            }
        if any(not row["name"] for row in self._airport_rows.values()):
            raise AdapterError("트리니티 노선 데이터에 공항 이름이 없다")

        self._japan_date_to = _compact_date(horizon, label="판매 종료일")

    def _load_japan_date_to(self, page: Page) -> None:
        """페이지 초기화 응답에서 일본 노선의 판매 종료일만 읽는다."""
        config = self._airport_config(page)
        try:
            raw = json.loads(config["data"]["contiFareSearchAvailDateList"])["JAP"]
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise AdapterError("트리니티 판매 종료일 초기화 구조가 바뀌었다") from exc
        self._japan_date_to = _compact_date(raw, label="판매 종료일")

    # ------------------------------------------------------------------
    # 가격 fetch / 순수 parse
    # ------------------------------------------------------------------

    def fetch(self, o: str, d: str, trip_type: str, pos: str) -> list[RawCapture]:
        require_supported(self, o, d, trip_type, pos, label=self.label)

        page = self._ensure_page()
        if self._japan_date_to is None:
            self._load_japan_date_to(page)
        assert self._japan_date_to is not None
        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        request_fields = {
            "tripType": "RT",
            "bookingType": "HI",
            "currency": "KRW",
            "depAirport": o,
            "arrAirport": d,
            "baseDeptAirportCode": o,
        }
        common = capture_fields(
            self, endpoint="calendar_rt", request_url=FARE_URL,
            request_method="POST", request_body=urlencode(request_fields),
            o=o, d=d, date_from=today, date_to=self._japan_date_to,
        )
        try:
            with page.expect_response(
                lambda response: response.url.split("?", 1)[0] == FARE_URL
                and response.request.method == "POST",
                timeout=self.timeout_ms,
            ) as response_info:
                page.evaluate(
                    """args => calendarLowestFareAppend(
                        args.tripType, args.bookingType, args.currency,
                        args.depAirport, args.arrAirport, 0
                    )""",
                    request_fields,
                )
            response = response_info.value
            return [
                RawCapture(
                    **common,
                    http_status=response.status,
                    content_type=response.headers.get("content-type"),
                    body=response.body(),
                )
            ]
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            return [
                RawCapture(
                    **common, transport_error=f"{type(exc).__name__}: {exc}"
                )
            ]

    def capture_directions(self, cap: RawCapture) -> list[tuple[str, str]]:
        """이 capture 1건은 왕복 두 방향을 함께 덮는다.

        응답의 ``OW`` 맵이 ``O->D``, ``RT`` 맵이 ``D->O``다. 그래서
        "모든 달력 행이 비운항"이라는 판정도 두 방향 모두에 대한 관측이다.
        """
        return [
            (cap.req_origin, cap.req_destination),
            (cap.req_destination, cap.req_origin),
        ]

    def parse(self, cap: RawCapture) -> list[PriceObs]:
        assert_parsable(cap, {"calendar_rt"}, label=self.label)
        if cap.req_trip_type != "RT" or cap.req_pos != "KOR" or cap.req_currency != "KRW":
            raise ParseError("트리니티 파서가 지원하지 않는 요청 축이다")

        try:
            payload = json.loads(cap.body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ParseError("트리니티 달력 응답이 JSON이 아니다") from exc
        if not isinstance(payload, dict):
            raise ParseError("트리니티 달력 최상위가 객체가 아니다")
        try:
            direction_maps = {"OW": payload["OW"], "RT": payload["RT"]}
            sale_map = payload["routeSaleYnMap"]
            show_fare = payload["showLowestFareRoute"]["showLowestFareRouteYn"]
        except (KeyError, TypeError) as exc:
            raise ParseError("트리니티 달력 필수 응답 필드가 없다") from exc
        if show_fare not in {"Y", "N"}:
            raise ParseError(f"트리니티 showLowestFareRouteYn={show_fare!r}")
        if not isinstance(sale_map, dict):
            raise ParseError("트리니티 routeSaleYnMap이 객체가 아니다")

        expected_directions = {
            "OW": (cap.req_origin, cap.req_destination, "RT_OUT"),
            "RT": (cap.req_destination, cap.req_origin, "RT_IN"),
        }
        try:
            date_from = date.fromisoformat(cap.req_date_from)
            date_to = date.fromisoformat(cap.req_date_to)
        except ValueError as exc:
            raise ParseError("capture의 트리니티 요청 날짜 범위가 잘못됐다") from exc
        if date_to < date_from:
            raise ParseError("capture의 트리니티 요청 종료일이 시작일보다 빠르다")

        rows: list[PriceObs] = []
        operating_flags: list[bool] = []
        for payload_key, values in direction_maps.items():
            if not isinstance(values, dict) or not values:
                raise ParseError(f"트리니티 {payload_key} 날짜 맵이 비었거나 객체가 아니다")
            origin, destination, row_trip_type = expected_directions[payload_key]
            sale_key = f"{origin}_{destination}"
            sale_yn = sale_map.get(sale_key)
            if sale_yn not in {"Y", "N"}:
                raise ParseError(f"트리니티 routeSaleYnMap[{sale_key!r}]={sale_yn!r}")

            seen_dates: set[date] = set()
            actual_dates: set[date] = set()
            for raw_key, raw_value in values.items():
                travel_day = _compact_date(raw_key, label=f"{payload_key} key")
                if travel_day in seen_dates:
                    raise ParseError(f"트리니티 {payload_key} 중복 날짜={travel_day}")
                seen_dates.add(travel_day)
                if travel_day > date_to:
                    raise ParseError(
                        f"트리니티 {payload_key} 날짜 {travel_day}가 "
                        f"요청 창 {date_from}..{date_to} 뒤로 넘친다"
                    )
                if travel_day >= date_from:
                    actual_dates.add(travel_day)
                if not isinstance(raw_value, str):
                    raise ParseError(
                        f"트리니티 {payload_key}[{raw_key}] 값이 문자열이 아니다"
                    )
                fields = raw_value.split("|")
                if len(fields) != 10:
                    raise ParseError(
                        f"트리니티 {payload_key}[{raw_key}] 필드 수={len(fields)}"
                    )
                value_day = _compact_date(fields[0], label=f"{payload_key} value")
                if value_day != travel_day:
                    raise ParseError(
                        f"트리니티 날짜 key != value: {raw_key} != {fields[0]}"
                    )
                wire = (fields[1], fields[2])
                if wire != (origin, destination):
                    raise ParseError(
                        "트리니티 req != wire: "
                        f"요청={(origin, destination)}, wire={wire}"
                    )

                sold_out, business_sold_out, operating, business_operating = fields[3:7]
                flags = (sold_out, business_sold_out, operating, business_operating)
                if any(flag not in {"Y", "N"} for flag in flags):
                    raise ParseError(
                        f"트리니티 {payload_key}[{raw_key}] Y/N 플래그={flags}"
                    )
                fare_amount = _integer_amount(
                    fields[7], label=f"{payload_key}[{raw_key}] fare"
                )
                total_amount = _integer_amount(
                    fields[8], label=f"{payload_key}[{raw_key}] total fare"
                )
                if fare_amount < 0 or total_amount < 0:
                    raise ParseError(f"트리니티 {payload_key}[{raw_key}] 음수 운임")

                is_operating = operating == "Y"
                has_sellable_cabin = sold_out == "N" or (
                    business_operating == "Y" and business_sold_out == "N"
                )
                # "팔 수 있는 운임이 있다"의 근거는 매진 플래그가 아니라 운임종류다.
                # 실측 800행(2026-09-10 CJJ-FUK / CJJ-KIX): 총액이 있는 762행은 모두
                # 운임종류가 있었고, 총액 0인 38행은 예외 없이 운임종류가 빈 문자열
                # 이었다. 그 38행에는 soldOut=N이면서 총액 0인 행도 2건 있었다
                # (당일 출발분). 매진 플래그만 보면 그 행이 "판매 가능한 0원"이 되어
                # 파서가 죽는다 — 실제로 그날 트리니티 수집 전체가 그렇게 끊겼다.
                fare_type = fields[9] or None
                if (fare_type is None) != (total_amount == 0):
                    raise ParseError(
                        f"트리니티 {payload_key}[{raw_key}] 운임종류={fare_type!r}인데 "
                        f"총액={total_amount} (실측 계약: 총액 0 <-> 운임종류 없음)"
                    )
                amount = (
                    total_amount
                    if fare_type is not None
                    and is_operating
                    and sale_yn == "Y"
                    and show_fare == "Y"
                    and has_sellable_cabin
                    else None
                )

                # 서버 날짜가 아직 전날이면 창 앞의 하루가 붙는다. 값 구조와
                # req != wire 검사는 위에서 그대로 수행하고, 관측 행만 버린다.
                if travel_day < date_from:
                    continue
                operating_flags.append(is_operating)

                rows.append(
                    PriceObs(
                        carrier=self.carrier,
                        origin=origin,
                        destination=destination,
                        travel_date=travel_day.isoformat(),
                        trip_type=row_trip_type,
                        point_of_sale=cap.req_pos,
                        currency=cap.req_currency,
                        price_kind="calendar",
                        amount=amount,
                        extras={
                            "fareAmount": fare_amount,
                            "fareType": fare_type,
                            "soldOut": sold_out == "Y",
                            "businessSoldOut": business_sold_out == "Y",
                            "flightOperating": is_operating,
                            "businessOperating": business_operating == "Y",
                            "routeSaleYn": sale_yn,
                            "showLowestFareRouteYn": show_fare,
                        },
                    )
                )

            # 창 시작부터는 빠짐없이 와야 하지만, 끝은 노선별 판매 종료일에서
            # 일찍 멈출 수 있다. 2026-12-19 실측: 초기화 응답의 일본 판매
            # 종료일은 2027-10-31인데 PUS-CTS, PUS-NRT, TAE-CTS는 양방향 모두
            # 2027-10-18에서 끝났다(같은 날 다른 16개 노선은 10-31까지).
            if not actual_dates:
                raise ParseError(f"트리니티 {payload_key} 요청 창 안의 날짜가 없다")
            last_date = max(actual_dates)
            expected_dates = {
                date.fromordinal(ordinal)
                for ordinal in range(date_from.toordinal(), last_date.toordinal() + 1)
            }
            if actual_dates != expected_dates:
                missing = sorted(expected_dates - actual_dates)
                extra = sorted(actual_dates - expected_dates)
                raise ParseError(
                    f"트리니티 {payload_key} 날짜 범위 불완전: "
                    f"missing={missing[:3]}, extra={extra[:3]}"
                )

        if not any(operating_flags):
            raise NoServiceError(
                f"{cap.req_origin}<->{cap.req_destination}: 모든 달력 행이 명시적 비운항"
            )
        return rows
