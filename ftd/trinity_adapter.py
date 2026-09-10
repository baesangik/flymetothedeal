"""트리니티항공 한국발 일본 왕복 달력 어댑터.

정상 화면 표시 Chrome으로 메인 예약 화면을 연 뒤, 페이지가 포함한 실제 공항/
노선 데이터에서 홈페이지(``HP``)에 열려 있는 한일 직항만 고른다. 가격은 화면의
달력이 사용하는 ``POST /ajax/booking/getLowestFare`` 응답을 그대로 캡처한다.

2026-09-10 실제 화면과 ICN-KIX 응답에서 확인한 계약은 다음과 같다.

* 한 응답에 출국 ``OW``와 귀국 ``RT`` 날짜 맵이 함께 들어 있다.
* 맵 값은 ``|`` 구분 10필드이며 날짜, 실제 구간, 일반/비즈니스 매진 여부,
  일반/비즈니스 운항 여부, 운임, 세금 포함 총액, 운임종류 순서다.
* 화면은 8번째(0-based) 세금 포함 총액을 표시한다. 일반석이 매진이어도 운항 중인
  비즈니스석이 남아 있으면 같은 필드의 총액을 표시한다.
* 응답의 ``OW``는 O->D ``RT_OUT``, ``RT``는 D->O ``RT_IN``이다. 상대편 날짜를
  포함하지 않으므로 pair_date/itinerary_key는 비워 둔다.
* 일반 request context에서 같은 POST를 재현하면 Akamai가 403을 반환했다. 따라서
  우회하지 않고 실제 페이지의 ``calendarLowestFareAppend``가 보내는 AJAX 응답을
  Playwright로 관찰한다.
"""

from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import time
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from ftd.adapter import (
    AdapterError,
    NoServiceError,
    NonIntegerAmountError,
    ParseError,
    PriceObs,
    RawCapture,
    Route,
)

BOOKING_URL = "https://www.trinityairways.com/app/main#none"
FARE_URL = "https://www.trinityairways.com/ajax/booking/getLowestFare"
DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "data" / "trinity-browser"

_DATE_KEY = re.compile(r"\d{8}\Z")
_CHALLENGE_MARKERS = (
    "access denied",
    "captcha",
    "verify you are human",
    "checking your browser",
    "challenge-platform",
    "잠시만 기다리십시오",
    "보안 확인",
    "사람인지 확인",
)


class BotChallengeError(ParseError):
    """봇 차단/확인 화면을 만났다. 우회하지 않고 중단한다."""


class UnsupportedRequest(AdapterError):
    """현재 어댑터 범위 밖의 POS/여정 종류다."""


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _looks_like_challenge(text: str) -> bool:
    folded = text.casefold()
    return any(marker in folded for marker in _CHALLENGE_MARKERS)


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


class TrinityAirwaysAdapter:
    """트리니티항공 한국 POS/KRW 한국발 일본 왕복 달력 수집기."""

    carrier = "TW"
    parser_version = "trinity-calendar-1"

    def __init__(
        self,
        *,
        headless: bool = False,
        profile_dir: Path | str | None = DEFAULT_PROFILE,
        channel: str = "chrome",
        timeout_ms: int = 30_000,
    ):
        self.headless = headless
        self.profile_dir = None if profile_dir is None else Path(profile_dir)
        self.channel = channel
        self.timeout_ms = timeout_ms
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._chrome_process: subprocess.Popen | None = None
        self._routes: list[Route] | None = None
        self._airport_rows: dict[str, dict] = {}
        self._japan_date_to: date | None = None

    def __enter__(self) -> "TrinityAirwaysAdapter":
        try:
            self._ensure_page()
            return self
        except Exception:
            self.close()
            raise

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def close(self) -> None:
        try:
            if self._context is not None and self._chrome_process is None:
                self._context.close()
            if self._browser is not None:
                self._browser.close()
        finally:
            if self._chrome_process is not None and self._chrome_process.poll() is None:
                self._chrome_process.terminate()
                try:
                    self._chrome_process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self._chrome_process.kill()
                    self._chrome_process.wait(timeout=5)
            if self._playwright is not None:
                self._playwright.stop()
        self._page = None
        self._context = None
        self._browser = None
        self._chrome_process = None
        self._playwright = None

    # ------------------------------------------------------------------
    # 정상 Chrome / 노선 발견
    # ------------------------------------------------------------------

    def _ensure_page(self) -> Page:
        if self._page is not None and not self._page.is_closed():
            return self._page

        self._playwright = sync_playwright().start()
        chromium = self._playwright.chromium
        if self.profile_dir is not None:
            if self.headless:
                raise AdapterError("지속 프로필은 화면 표시 일반 Chrome에서만 지원한다")
            self._launch_regular_chrome(chromium)
        else:
            self._browser = chromium.launch(channel=self.channel, headless=self.headless)
            self._context = self._browser.new_context(
                locale="ko-KR", timezone_id="Asia/Seoul"
            )
            self._page = self._context.new_page()
            self._page.goto(
                BOOKING_URL, wait_until="domcontentloaded", timeout=self.timeout_ms
            )

        page = self._page
        page.set_default_timeout(self.timeout_ms)
        try:
            page.locator("#btn_search_rt").filter(visible=True).wait_for(
                state="visible", timeout=self.timeout_ms
            )
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            self._raise_page_failure(page, exc)
        self._assert_no_challenge(page)
        return page

    @staticmethod
    def _free_debug_port() -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def _chrome_executable(self) -> str:
        candidates = {
            "chrome": ("google-chrome", "google-chrome-stable"),
            "chrome-beta": ("google-chrome-beta",),
            "chrome-dev": ("google-chrome-unstable",),
        }.get(self.channel, (self.channel,))
        for candidate in candidates:
            executable = shutil.which(candidate)
            if executable is not None:
                return executable
        raise AdapterError(
            f"Chrome channel={self.channel!r} 실행 파일을 찾지 못했다: "
            f"{', '.join(candidates)}"
        )

    def _launch_regular_chrome(self, chromium) -> None:
        assert self.profile_dir is not None
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        port = self._free_debug_port()
        self._chrome_process = subprocess.Popen(
            [
                self._chrome_executable(),
                f"--remote-debugging-port={port}",
                "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={self.profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--lang=ko-KR",
                BOOKING_URL,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        endpoint = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + self.timeout_ms / 1000
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            if self._chrome_process.poll() is not None:
                raise AdapterError(
                    "일반 Chrome이 시작 중 종료됐다"
                    f"(rc={self._chrome_process.returncode})"
                )
            try:
                self._browser = chromium.connect_over_cdp(endpoint, timeout=1_000)
                break
            except (PlaywrightError, PlaywrightTimeoutError) as exc:
                last_error = exc
                time.sleep(0.1)
        else:
            raise AdapterError(f"일반 Chrome DevTools 연결 실패: {last_error}")

        if not self._browser.contexts:
            raise AdapterError("일반 Chrome에 기본 browser context가 없다")
        self._context = self._browser.contexts[0]
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()

    def _raise_page_failure(self, page: Page, exc: Exception) -> None:
        try:
            title = page.title()
            content = page.content()[:200_000]
        except PlaywrightError:
            title, content = "", ""
        if _looks_like_challenge(f"{title}\n{content}"):
            raise BotChallengeError(
                "트리니티항공 봇 차단/확인 화면 감지; 재시도하지 않고 중단"
            ) from exc
        raise AdapterError(f"트리니티항공 예약 페이지 초기화 실패: {exc}") from exc

    def _assert_no_challenge(self, page: Page) -> None:
        title = page.title()
        if _looks_like_challenge(title):
            raise BotChallengeError(
                "트리니티항공 봇 차단/확인 화면 감지; 재시도하지 않고 중단"
            )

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

    def routes(self) -> list[Route]:
        if self._routes is not None:
            return list(self._routes)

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

        route_pairs = sorted(
            (o, d)
            for o, d in direct_hp
            if o in korean and d in japanese and (d, o) in direct_hp
        )
        if not route_pairs:
            raise AdapterError("페이지 데이터에서 한국발 일본 왕복 직항을 찾지 못했다")

        for o, d in route_pairs:
            item = direct_hp[(o, d)]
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
        self._routes = [Route(self.carrier, o, d) for o, d in route_pairs]
        return list(self._routes)

    def airport_rows(self) -> list[dict]:
        self.routes()
        return [self._airport_rows[key] for key in sorted(self._airport_rows)]

    # ------------------------------------------------------------------
    # 가격 fetch / 순수 parse
    # ------------------------------------------------------------------

    def fetch(self, o: str, d: str, trip_type: str, pos: str) -> list[RawCapture]:
        if trip_type != "RT":
            raise UnsupportedRequest(
                "현재 TrinityAirwaysAdapter는 한국발 일본 왕복(RT)만 지원한다"
            )
        if pos != "KOR":
            raise UnsupportedRequest("현재 TrinityAirwaysAdapter의 POS는 KOR만 지원한다")
        if Route(self.carrier, o, d) not in set(self.routes()):
            raise UnsupportedRequest(
                f"트리니티 홈페이지에서 확인되지 않은 한국발 일본 왕복 직항: {o}->{d}"
            )

        page = self._ensure_page()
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
        common = dict(
            carrier=self.carrier,
            endpoint="calendar_rt",
            captured_at=_utc_now(),
            request_url=FARE_URL,
            request_method="POST",
            request_body=urlencode(request_fields),
            req_origin=o,
            req_destination=d,
            req_trip_type="RT",
            req_pos="KOR",
            req_currency="KRW",
            req_date_from=today.isoformat(),
            req_date_to=self._japan_date_to.isoformat(),
            parser_version=self.parser_version,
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

    def parse(self, cap: RawCapture) -> list[PriceObs]:
        if cap.body is None:
            raise ParseError("본문 없는 capture는 파싱할 수 없다")
        text = cap.body.decode("utf-8", "ignore")
        if cap.http_status in (403, 429) or _looks_like_challenge(text):
            raise BotChallengeError(
                f"{cap.request_url}: HTTP {cap.http_status} 차단/확인 화면; 중단"
            )
        if cap.http_status != 200:
            raise ParseError(f"{cap.request_url}: HTTP {cap.http_status}")
        if cap.endpoint != "calendar_rt":
            raise ParseError(f"알 수 없는 트리니티 endpoint={cap.endpoint!r}")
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

            actual_dates: set[date] = set()
            for raw_key, raw_value in values.items():
                travel_day = _compact_date(raw_key, label=f"{payload_key} key")
                if travel_day in actual_dates:
                    raise ParseError(f"트리니티 {payload_key} 중복 날짜={travel_day}")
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
                operating_flags.append(is_operating)
                has_sellable_cabin = sold_out == "N" or (
                    business_operating == "Y" and business_sold_out == "N"
                )
                amount = (
                    total_amount
                    if is_operating
                    and sale_yn == "Y"
                    and show_fare == "Y"
                    and has_sellable_cabin
                    else None
                )
                if amount == 0:
                    raise ParseError(
                        f"트리니티 {payload_key}[{raw_key}] 판매 가능 총액=0"
                    )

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
                            "fareType": fields[9] or None,
                            "soldOut": sold_out == "Y",
                            "businessSoldOut": business_sold_out == "Y",
                            "flightOperating": is_operating,
                            "businessOperating": business_operating == "Y",
                            "routeSaleYn": sale_yn,
                            "showLowestFareRouteYn": show_fare,
                        },
                    )
                )

            expected_dates = {
                date.fromordinal(ordinal)
                for ordinal in range(date_from.toordinal(), date_to.toordinal() + 1)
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
