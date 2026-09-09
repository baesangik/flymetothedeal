"""제주항공 한국발 일본 왕복 달력 어댑터.

정상적인 화면 표시 Chrome을 먼저 띄우고 Playwright가 CDP로 연결한다. 노선은
제주항공 예약 화면이 실제로 사용하는 출발지/도착지 JSON에서 발견하고, 가격은
같은 Chrome 페이지 안에서 쿠키를 공유하는 ``fetch``로 받는다.

2026-09-09 실제 Chrome 예약 화면에서 확인한 흐름은 다음과 같다.

* 하단의 별도 "최저가 달력"이 아니라 메인 예약 폼의 날짜 달력을 사용한다.
* 날짜 달력은 ``searchlowestFareCalendar.json`` POST 한 번에 왕복 두 방향을
  함께 보낸다. ``tripRoute``에는 O->D와 D->O가 각각 한 항목씩 들어간다.
* 응답의 ``data.lowfares.lowFareDateMarkets``에도 두 방향 행이 섞여 있으므로
  배열 위치가 아니라 각 행의 origin/destination으로 RT_OUT/RT_IN을 가른다.
* 달력에는 두 달이 보인다. 월 이동은 한 달씩이지만 응답은 대략 요청 월과 다음
  월을 함께 담는다. 따라서 180일 수집은 시작 월을 두 달씩 옮겨 요청 수를
  줄이고, 응답 경계 밖 행(실측상 이전 달 말일이 하나 붙기도 함)은 capture의
  req_date_from/req_date_to로 잘라낸다.
* ``lowestFareAmount``가 있으면 표시 총액은 fareAmount + taxesAndFeesAmount다.
  필드가 없고 noFlights=false면 화면의 "마감", noFlights=true면 명시적 미운항이다.
* 부산->오사카(7C1351, 117,300원)와 오사카->인천(7C1308, 355,200원)을 각각
  왕복 조회의 방향별 구성가격으로 얻은 뒤 같은 날짜의 다구간으로 조회했을 때
  항공편/잔여석/구간가가 같았고 총액도 472,500원으로 정확히 합산됐다. 따라서
  제주항공의 왕복 방향별 달력 행은 다구간 후보 간선으로 보존한다. 다만 달력은
  조회 시점에 변할 수 있으므로 실제 구매가는 availability 재검증 대상이다.

한 HTTP 응답에 양방향이 들어가도 raw_capture는 요청 1회당 1행 원칙을 지킨다.
러너는 파싱된 실제 방향별로 route_snapshot을 나눠 기록한다.
"""

from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import time
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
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

BOOKING_URL = "https://www.jejuair.net/ko/main/base/index.do#a"
API_ROOT = "https://sec.jejuair.net/ko/ibe/booking"
DEPARTURE_URL = f"{API_ROOT}/selectDepartureStations.json"
ARRIVAL_URL = f"{API_ROOT}/selectArrivalStations.json"
CALENDAR_URL = f"{API_ROOT}/searchlowestFareCalendar.json"
DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "data" / "jejuair-browser"
PAGE_ID = "0000000127"
CHANNEL_CODE = "WPC"
AGENT_ID = "sys_web.kr"
CALENDAR_DAYS = 180

_IATA = re.compile(r"[A-Z]{3}\Z")
_DATE_TIME = re.compile(r"(\d{4}-\d{2}-\d{2})T.*\Z")
_COMPACT_DATE = re.compile(r"\d{8}\Z")
_CHALLENGE_MARKERS = (
    "captcha",
    "verify you are human",
    "checking your browser",
    "cloudflare",
    "challenge-platform",
    "잠시만 기다리십시오",
    "보안 확인",
    "사람인지 확인",
)


class BotChallengeError(ParseError):
    """CAPTCHA/봇 차단을 만났다. 우회하거나 재시도하지 않고 중단한다."""


class UnsupportedRequest(AdapterError):
    """아직 구현 범위가 아닌 POS/여정 종류다."""


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _looks_like_challenge(text: str) -> bool:
    folded = text.casefold()
    return any(marker in folded for marker in _CHALLENGE_MARKERS)


def _month_start(value: date) -> date:
    return value.replace(day=1)


def _add_months(value: date, months: int) -> date:
    index = value.year * 12 + value.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _month_end(value: date) -> date:
    return value.replace(day=monthrange(value.year, value.month)[1])


def _calendar_windows(today: date, days: int = CALENDAR_DAYS) -> list[tuple[date, date, date]]:
    """(API searchStartDate, 보존 시작일, 보존 종료일) 목록을 만든다.

    실응답은 요청 월과 다음 월을 함께 주므로 두 달씩 전진한다. 첫/마지막 응답은
    실제 180일 범위로 자른다. 반환값은 테스트 가능한 순수 계산이다.
    """
    if days <= 0:
        raise ValueError("calendar days는 양수여야 한다")
    horizon = today + timedelta(days=days - 1)
    search_month = _month_start(today)
    windows: list[tuple[date, date, date]] = []
    while search_month <= horizon:
        response_end = _month_end(_add_months(search_month, 1))
        windows.append((search_month, max(today, search_month), min(horizon, response_end)))
        search_month = _add_months(search_month, 2)
    return windows


class JejuAirAdapter:
    """제주항공 한국 POS/KRW 한국발 일본 왕복 달력 수집기."""

    carrier = "7C"
    parser_version = "jejuair-calendar-1"

    def __init__(
        self,
        *,
        headless: bool = False,
        profile_dir: Path | str | None = DEFAULT_PROFILE,
        channel: str = "chrome",
        timeout_ms: int = 30_000,
        calendar_days: int = CALENDAR_DAYS,
    ):
        self.headless = headless
        self.profile_dir = None if profile_dir is None else Path(profile_dir)
        self.channel = channel
        self.timeout_ms = timeout_ms
        self.calendar_days = calendar_days
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._chrome_process: subprocess.Popen | None = None
        self._routes: list[Route] | None = None
        self._airport_rows: dict[str, dict] = {}

    def __enter__(self) -> "JejuAirAdapter":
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
    # 정상 Chrome 세션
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
            page.get_by_text("항공권 예매", exact=True).first.wait_for(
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
            f"Chrome channel={self.channel!r} 실행 파일을 찾지 못했다: {', '.join(candidates)}"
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
                    f"일반 Chrome이 시작 중 종료됐다(rc={self._chrome_process.returncode})"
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
                "제주항공 CAPTCHA/확인 화면 감지; 재시도하지 않고 중단"
            ) from exc
        raise AdapterError(f"제주항공 예약 페이지 초기화 실패: {exc}") from exc

    def _assert_no_challenge(self, page: Page) -> None:
        title = page.title()
        marker_count = page.locator(
            "iframe[src*='captcha' i], [id*='captcha' i], [class*='captcha' i]"
        ).count()
        if marker_count or _looks_like_challenge(title):
            raise BotChallengeError(
                "제주항공 CAPTCHA/확인 화면 감지; 재시도하지 않고 중단"
            )

    @staticmethod
    def _request_headers() -> dict[str, str]:
        # 2026-09-09 실제 달력 XHR에서 확인한 익명 PC 웹 헤더다. Playwright의
        # APIRequestContext로 같은 POST를 보내면 403이지만, 정상 Chrome 페이지의
        # fetch로 이 헤더를 보내면 200이다. 따라서 브라우저 밖 우회 경로를 두지
        # 않고 page.evaluate(fetch)를 사용한다.
        return {
            "AgentId": AGENT_ID,
            "Channel-Code": CHANNEL_CODE,
            "User-Id": "",
            "User-Name": "",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        }

    def _browser_post(self, url: str, form: dict[str, str]) -> dict:
        """정상 Chrome의 origin/cookie/network stack으로 form POST를 보낸다."""
        page = self._ensure_page()
        try:
            result = page.evaluate(
                """
                async ({url, form, headers}) => {
                  try {
                    const response = await fetch(url, {
                      method: "POST",
                      credentials: "include",
                      headers,
                      body: new URLSearchParams(form).toString(),
                    });
                    return {
                      status: response.status,
                      headers: Object.fromEntries(response.headers.entries()),
                      body: await response.text(),
                    };
                  } catch (error) {
                    return {error: `${error.name}: ${error.message}`};
                  }
                }
                """,
                {"url": url, "form": form, "headers": self._request_headers()},
            )
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}
        if not isinstance(result, dict):
            return {"error": f"browser fetch 결과가 객체가 아니다: {type(result).__name__}"}
        return result

    # ------------------------------------------------------------------
    # 노선 발견
    # ------------------------------------------------------------------

    def _station_payload(self, url: str, form: dict[str, str]) -> list[dict]:
        result = self._browser_post(url, form)
        if result.get("error"):
            raise AdapterError(f"제주항공 공항 목록 요청 실패: {result['error']}")
        status = result.get("status")
        body = str(result.get("body", "")).encode()
        if status in (403, 429) or _looks_like_challenge(body.decode("utf-8", "ignore")):
            raise BotChallengeError(
                f"제주항공 공항 목록 HTTP {status}; 재시도하지 않고 중단"
            )
        if status != 200:
            raise AdapterError(f"제주항공 공항 목록 HTTP {status}: {url}")
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AdapterError("제주항공 공항 목록 응답이 JSON이 아니다") from exc
        try:
            stations = payload["data"]["data"]["stations"]
        except (KeyError, TypeError) as exc:
            raise AdapterError("제주항공 공항 목록 data.data.stations가 없다") from exc
        if payload.get("code") != "0000" or not isinstance(stations, list):
            raise AdapterError(
                f"제주항공 공항 목록 응답 구조/코드 오류: code={payload.get('code')!r}"
            )
        if not stations or not all(isinstance(row, dict) for row in stations):
            raise AdapterError("제주항공 공항 목록 stations가 빈 목록이거나 객체 배열이 아니다")
        return stations

    @staticmethod
    def _physical_stations(rows: list[dict]) -> list[dict]:
        """SEL처럼 같은 cityCode의 실제 공항들을 묶는 광역 코드를 제외한다."""
        result = []
        for row in rows:
            code = row.get("stationCode")
            city = row.get("cityCode")
            if not isinstance(code, str) or not _IATA.fullmatch(code):
                raise AdapterError(f"제주항공 공항 코드가 IATA 3자리가 아니다: {code!r}")
            is_metro = code == city and any(
                other.get("cityCode") == code and other.get("stationCode") != code
                for other in rows
            )
            if not is_metro:
                result.append(row)
        return result

    @staticmethod
    def _airport_row(row: dict) -> dict:
        return {
            "iata": row["stationCode"],
            "name": row.get("stationName"),
            "country": row.get("countryCode"),
            "region": row.get("area"),
            "tz": None,
        }

    def routes(self) -> list[Route]:
        """공식 출발/도착지 응답에서 한국발 일본 노선을 발견한다.

        출발지 목록 1회 뒤 한국의 실제 출발 공항마다 도착지 목록을 1회 요청한다.
        가격 달력이나 날짜별 요청은 발생시키지 않고 결과는 세션 동안 캐시한다.
        """
        if self._routes is not None:
            return list(self._routes)

        self._ensure_page()
        common = {
            "bookType": "Common",
            "cultureCode": "ko-KR",
            "pageId": PAGE_ID,
        }
        departures = self._station_payload(DEPARTURE_URL, common)
        korean = [
            row for row in self._physical_stations(departures)
            if row.get("countryCode") == "KR"
        ]
        if not korean:
            raise AdapterError("제주항공 출발지 응답에서 한국 공항을 찾지 못했다")

        routes: list[Route] = []
        for origin_row in korean:
            origin = origin_row["stationCode"]
            arrivals = self._station_payload(
                ARRIVAL_URL, {**common, "originAirport": origin}
            )
            japan = [
                row for row in self._physical_stations(arrivals)
                if row.get("countryCode") == "JP"
            ]
            if not japan:
                continue
            self._airport_rows[origin] = self._airport_row(origin_row)
            for row in japan:
                destination = row["stationCode"]
                self._airport_rows[destination] = self._airport_row(row)
                routes.append(Route(self.carrier, origin, destination))

        if not routes:
            raise AdapterError("제주항공 응답에서 한국발 일본 노선을 하나도 찾지 못했다")
        self._routes = sorted(set(routes), key=lambda route: (route.origin, route.destination))
        return list(self._routes)

    def airport_rows(self) -> list[dict]:
        self.routes()
        return [self._airport_rows[key] for key in sorted(self._airport_rows)]

    # ------------------------------------------------------------------
    # 달력 fetch / 순수 parse
    # ------------------------------------------------------------------

    def fetch(self, o: str, d: str, trip_type: str, pos: str) -> list[RawCapture]:
        if trip_type != "RT":
            raise UnsupportedRequest("현재 JejuAirAdapter는 한국발 일본 왕복(RT)만 지원한다")
        if pos != "KOR":
            raise UnsupportedRequest("현재 JejuAirAdapter의 POS는 KOR만 지원한다")
        if Route(self.carrier, o, d) not in set(self.routes()):
            raise UnsupportedRequest(
                f"제주항공 응답에서 확인되지 않은 한국발 일본 노선: {o}->{d}"
            )

        self._ensure_page()
        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        return [
            self._calendar_capture(o, d, search_month, date_from, date_to)
            for search_month, date_from, date_to in _calendar_windows(
                today, self.calendar_days
            )
        ]

    def _calendar_capture(
        self, o: str, d: str, search_month: date, date_from: date, date_to: date
    ) -> RawCapture:
        request_payload = {
            "tripRoute": [
                {
                    "searchStartDate": search_month.isoformat(),
                    "originAirport": o,
                    "destinationAirport": d,
                },
                {
                    "searchStartDate": search_month.isoformat(),
                    "originAirport": d,
                    "destinationAirport": o,
                },
            ],
            "passengers": [{"type": "ADT", "count": "1"}],
        }
        calendar_json = json.dumps(request_payload, ensure_ascii=False, separators=(",", ":"))
        form = {"lowestFareCalendar": calendar_json, "pageId": PAGE_ID}
        common = dict(
            carrier=self.carrier,
            endpoint="calendar_rt",
            captured_at=_utc_now(),
            request_url=CALENDAR_URL,
            request_method="POST",
            request_body=urlencode(form),
            req_origin=o,
            req_destination=d,
            req_trip_type="RT",
            req_pos="KOR",
            req_currency="KRW",
            req_date_from=date_from.isoformat(),
            req_date_to=date_to.isoformat(),
            parser_version=self.parser_version,
        )
        result = self._browser_post(CALENDAR_URL, form)
        if not result.get("error"):
            return RawCapture(
                **common,
                http_status=result.get("status"),
                content_type=result.get("headers", {}).get("content-type"),
                body=str(result.get("body", "")).encode(),
            )
        return RawCapture(**common, transport_error=result["error"])

    @staticmethod
    def _minor_units(value, label: str) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise NonIntegerAmountError(f"{label}={value!r} (수가 아니다)")
        if value != int(value):
            raise NonIntegerAmountError(f"{label}={value!r} (소수부가 있다)")
        value = int(value)
        if value < 0:
            raise ParseError(f"{label}={value!r} (음수)")
        return value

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
            raise ParseError(f"알 수 없는 제주항공 endpoint={cap.endpoint!r}")

        try:
            payload = json.loads(cap.body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ParseError("제주항공 달력 응답이 JSON이 아니다") from exc
        if not isinstance(payload, dict) or payload.get("code") != "0000":
            code = payload.get("code") if isinstance(payload, dict) else None
            raise ParseError(f"제주항공 달력 최상위/응답 코드 오류: code={code!r}")
        try:
            lowfares = payload["data"]["lowfares"]
            markets = lowfares["lowFareDateMarkets"]
        except (KeyError, TypeError) as exc:
            raise ParseError("제주항공 달력 data.lowfares.lowFareDateMarkets가 없다") from exc
        if not isinstance(lowfares, dict) or not isinstance(markets, list):
            raise ParseError("제주항공 달력 lowfares/lowFareDateMarkets 구조가 다르다")
        if not markets:
            raise ParseError("제주항공 달력 행이 빈 배열인데 미운항 판정 근거가 없다")

        currency = lowfares.get("currencyCode")
        if currency != cap.req_currency:
            raise ParseError(
                f"제주항공 달력 currency={currency!r}, 요청={cap.req_currency!r}"
            )
        if lowfares.get("includeTaxesAndFees") is not True:
            raise ParseError("제주항공 달력이 세금/수수료 포함 총액 응답이 아니다")
        source = lowfares.get("source")
        active_dynamo = lowfares.get("activeDynamoDb")
        if not isinstance(source, str) or not isinstance(active_dynamo, bool):
            raise ParseError("제주항공 달력 source/activeDynamoDb 메타데이터가 다르다")

        expected = {
            (cap.req_origin, cap.req_destination): "RT_OUT",
            (cap.req_destination, cap.req_origin): "RT_IN",
        }
        wire_directions: set[tuple[str, str]] = set()
        seen: set[tuple[str, str, str]] = set()
        rows: list[PriceObs] = []
        retained_no_flights: list[bool] = []
        for index, item in enumerate(markets):
            if not isinstance(item, dict):
                raise ParseError(f"제주항공 달력 item[{index}]가 객체가 아니다")
            origin = item.get("origin")
            destination = item.get("destination")
            direction = (origin, destination)
            if direction not in expected:
                raise ParseError(
                    f"제주항공 달력 req != wire: 요청={sorted(expected)}, wire={direction}"
                )
            wire_directions.add(direction)

            raw_date = item.get("departureDate")
            if not isinstance(raw_date, str) or not (match := _DATE_TIME.fullmatch(raw_date)):
                raise ParseError(f"제주항공 달력 item[{index}] 날짜={raw_date!r}")
            try:
                travel_date = date.fromisoformat(match.group(1)).isoformat()
            except ValueError as exc:
                raise ParseError(
                    f"제주항공 달력 item[{index}] 잘못된 날짜={raw_date!r}"
                ) from exc
            compact_date = item.get("cvtDepartureDate")
            if not isinstance(compact_date, str) or not _COMPACT_DATE.fullmatch(compact_date):
                raise ParseError(
                    f"제주항공 달력 item[{index}] cvtDepartureDate={compact_date!r}"
                )
            if compact_date != travel_date.replace("-", ""):
                raise ParseError(
                    f"제주항공 달력 날짜 불일치: {raw_date!r} != {compact_date!r}"
                )
            no_flights = item.get("noFlights")
            is_holiday = item.get("isHoliday")
            if not isinstance(no_flights, bool) or not isinstance(is_holiday, bool):
                raise ParseError(
                    f"제주항공 달력 item[{index}] noFlights/isHoliday가 bool이 아니다"
                )

            key = (origin, destination, travel_date)
            if key in seen:
                raise ParseError(f"제주항공 달력 중복 날짜/방향={key}")
            seen.add(key)
            if not (cap.req_date_from <= travel_date <= cap.req_date_to):
                continue

            fare_data = item.get("lowestFareAmount")
            extras = {
                "noFlights": no_flights,
                "isHoliday": is_holiday,
                "cvtDepartureDate": compact_date,
                "calendarSource": source,
                "activeDynamoDb": active_dynamo,
                "includeTaxesAndFees": True,
            }
            if fare_data is None:
                amount = None
            else:
                if no_flights or not isinstance(fare_data, dict):
                    raise ParseError(
                        f"제주항공 달력 item[{index}] 운임과 noFlights가 모순되거나 객체가 아니다"
                    )
                fare = self._minor_units(fare_data.get("fareAmount"), "fareAmount")
                taxes = self._minor_units(
                    fare_data.get("taxesAndFeesAmount"), "taxesAndFeesAmount"
                )
                amount = fare + taxes
                extras.update({"fareAmount": fare, "taxesAndFeesAmount": taxes})

            retained_no_flights.append(no_flights)
            rows.append(
                PriceObs(
                    carrier=self.carrier,
                    origin=origin,
                    destination=destination,
                    travel_date=travel_date,
                    trip_type=expected[direction],
                    point_of_sale=cap.req_pos,
                    currency=currency,
                    price_kind="calendar",
                    amount=amount,
                    extras=extras,
                )
            )

        if wire_directions != set(expected):
            raise ParseError(
                f"제주항공 달력 방향 누락: expected={sorted(expected)}, wire={sorted(wire_directions)}"
            )
        if not rows:
            raise ParseError(
                f"제주항공 달력에 요청 범위 {cap.req_date_from}..{cap.req_date_to} 행이 없다"
            )
        if all(retained_no_flights):
            raise NoServiceError(
                f"{cap.req_origin}->{cap.req_destination} {cap.req_date_from}..{cap.req_date_to}: "
                "모든 달력 행 noFlights=true"
            )
        return rows
