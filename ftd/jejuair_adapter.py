"""제주항공 한국발 일본 왕복 달력 어댑터.

정상적인 화면 표시 Chrome을 먼저 띄우고 Playwright가 CDP로 연결한다. 노선은
메인 왕복 예약 카드의 공항 선택창에서 발견하고, 가격은 출발지/도착지를 실제로
선택한 뒤 달력의 다음 달 버튼을 누르면서 화면이 보낸 응답을 캡처한다.

2026-09-09 실제 Chrome 예약 화면에서 확인한 흐름은 다음과 같다.

* 하단의 별도 "최저가 달력"이 아니라 메인 예약 폼의 날짜 달력을 사용한다.
* 날짜 달력은 ``searchlowestFareCalendar.json`` POST 한 번에 왕복 두 방향을
  함께 보낸다. ``tripRoute``에는 O->D와 D->O가 각각 한 항목씩 들어간다.
* 응답의 ``data.lowfares.lowFareDateMarkets``에도 두 방향 행이 섞여 있으므로
  배열 위치가 아니라 각 행의 origin/destination으로 RT_OUT/RT_IN을 가른다.
* 달력에는 두 달이 보이지만 UI의 월 이동은 반드시 한 달씩이다. 2026-09-09
  CJU->KIX 실측에서는 9월 최초 요청 뒤 10/11/12/1/2월 버튼 이동까지 총 6회로
  2027-03-07을 덮었다. 이 중 11월과 1월 응답은 정상 ``data:{}``였고 다음 월
  응답이 다시 두 달을 채웠다. 그러므로 빈 성공 응답은 미운항으로 해석하지 않고
  UI 이동만 계속하며, 실제 lowfares가 추가 범위를 덮을 때만 capture로 돌려준다.
* 응답 경계 밖 행(실측상 이전 달 말일이 하나 붙기도 함)과 앞 응답과 겹친 날짜는
  capture의 req_date_from/req_date_to로 잘라낸다. 마지막에는 양방향 180일이 모두
  채워졌는지 파서가 검증한다.
* ``lowestFareAmount``가 있으면 표시 총액은 fareAmount + taxesAndFeesAmount다.
  필드가 없고 noFlights=false면 화면의 "마감", noFlights=true면 명시적 미운항이다.
* 부산->오사카(7C1351, 117,300원)와 오사카->인천(7C1308, 355,200원)을 각각
  왕복 조회의 방향별 구성가격으로 얻은 뒤 같은 날짜의 다구간으로 조회했을 때
  항공편/잔여석/구간가가 같았고 총액도 472,500원으로 정확히 합산됐다. 따라서
  제주항공의 왕복 방향별 달력 행은 다구간 후보 간선으로 보존한다. 다만 달력은
  조회 시점에 변할 수 있으므로 실제 구매가는 availability 재검증 대상이다.

한 데이터 응답에 양방향이 들어가도 raw_capture는 응답 1회당 1행 원칙을 지킨다.
UI가 월 이동 확인용으로 돌려주는 ``data:{}``에는 가격 원본이 없으므로 수집
capture가 아니라 다음 버튼 이동 결과로만 검사한다. 러너는 파싱된 실제 방향별로
route_snapshot을 나눠 기록한다.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import socket
import subprocess
import time
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs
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
CALENDAR_URL = (
    "https://sec.jejuair.net/ko/ibe/booking/searchlowestFareCalendar.json"
)
DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "data" / "jejuair-browser"
CALENDAR_DAYS = 180

log = logging.getLogger("ftd.jejuair")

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


def _calendar_search_months(today: date, days: int = CALENDAR_DAYS) -> list[date]:
    """UI에서 순서대로 방문할 수 있는 시작 월을 반환한다.

    달력은 한 달씩만 이동할 수 있다. 보통 마지막 여행월의 전월 응답에서 범위가
    모두 채워져 루프가 먼저 끝나지만, 빈 성공 응답에 대비해 마지막 여행월까지
    후보로 둔다.
    """
    if days <= 0:
        raise ValueError("calendar days는 양수여야 한다")
    horizon = today + timedelta(days=days - 1)
    search_month = _month_start(today)
    months = []
    while search_month <= _month_start(horizon):
        months.append(search_month)
        search_month = _add_months(search_month, 1)
    return months


class JejuAirAdapter:
    """제주항공 한국 POS/KRW 한국발 일본 왕복 달력 수집기."""

    carrier = "7C"
    parser_version = "jejuair-calendar-2"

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
        self._popup_checked = False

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
        self._dismiss_optional_popup(page)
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

    def _dismiss_optional_popup(self, page: Page) -> None:
        """메인 카드 클릭을 막는 지연 프로모션 팝업을 최초 한 번만 닫는다."""
        if self._popup_checked:
            return
        self._popup_checked = True
        close = page.locator("#btn-close-nday")
        try:
            close.wait_for(state="visible", timeout=5_000)
        except PlaywrightTimeoutError:
            return
        close.click()

    @staticmethod
    def _visible_station_buttons(page: Page, station_type: str):
        return page.locator(
            "button.choise__button:visible"
            f"[data-stationtype='{station_type}']"
        )

    def _open_departure_layer(self, page: Page):
        page.locator("#spanDepartureDesc").click()
        buttons = self._visible_station_buttons(page, "DEP")
        buttons.first.wait_for(state="visible", timeout=self.timeout_ms)
        return buttons

    def _open_japan_arrivals(self, page: Page):
        buttons = self._visible_station_buttons(page, "ARR")
        buttons.first.wait_for(state="visible", timeout=self.timeout_ms)
        japan_tab = page.locator(
            "button.tab__anchor:visible[id^='plugin-ARRtab-']"
        ).filter(has_text=re.compile(r"^일본"))
        if japan_tab.count() == 0:
            return page.locator(
                "button.choise__button:visible"
                "[data-stationtype='ARR'][data-countrycode='JP']"
            )
        if japan_tab.count() != 1:
            raise AdapterError("제주항공 도착지 선택창의 일본 탭 구조가 바뀌었다")
        japan_tab.click()
        page.wait_for_timeout(100)
        japan = page.locator(
            "button.choise__button:visible"
            "[data-stationtype='ARR'][data-countrycode='JP']"
        )
        return japan

    @staticmethod
    def _station_rows(buttons) -> list[dict]:
        rows = buttons.evaluate_all(
            """
            elements => elements.map(element => ({
              code: element.dataset.stationcode,
              name: element.dataset.stationname,
              country: element.dataset.countrycode,
              onlyOneWay: element.dataset.onlyoneway,
              enabled: !element.disabled && element.getAttribute('aria-disabled') !== 'true'
            }))
            """
        )
        if not isinstance(rows, list) or not rows:
            raise AdapterError("제주항공 공항 선택창에서 공항을 찾지 못했다")
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("code"), str):
                raise AdapterError("제주항공 공항 선택 DOM 구조가 바뀌었다")
            if not _IATA.fullmatch(row["code"]):
                raise AdapterError(f"제주항공 공항 코드가 IATA 3자리가 아니다: {row['code']!r}")
        return rows

    def _click_station(self, page: Page, station_type: str, code: str) -> None:
        if not _IATA.fullmatch(code):
            raise AdapterError(f"공항 코드가 IATA 3자리가 아니다: {code!r}")
        button = page.locator(
            "button.choise__button:visible"
            f"[data-stationtype='{station_type}'][data-stationcode='{code}']"
        )
        if button.count() != 1 or not button.is_enabled():
            raise AdapterError(f"제주항공 활성 {station_type} 공항 버튼 {code}를 찾지 못했다")
        button.click()

    def _close_station_layer(self, page: Page) -> None:
        close = page.locator("a.layer-close:visible")
        if close.count() != 1:
            raise AdapterError("제주항공 공항 선택창 닫기 버튼 구조가 바뀌었다")
        close.click()
        self._visible_station_buttons(page, "ARR").first.wait_for(
            state="hidden", timeout=self.timeout_ms
        )

    # ------------------------------------------------------------------
    # 노선 발견
    # ------------------------------------------------------------------

    def routes(self) -> list[Route]:
        """메인 왕복 예약 카드에서 한국발 일본 노선을 실제로 선택해 발견한다.

        ``서울(모든 공항)`` 같은 광역 선택지는 제외한다. 편도 전용으로 표시된
        도착지도 이 어댑터의 왕복 수집 대상에서는 제외한다.
        """
        if self._routes is not None:
            return list(self._routes)

        page = self._ensure_page()
        departures = self._station_rows(self._open_departure_layer(page))
        korean = [
            row for row in departures
            if row["enabled"]
            and row["country"] == "KR"
            and "모든 공항" not in (row["name"] or "")
        ]
        if not korean:
            raise AdapterError("제주항공 UI에서 한국 출발 공항을 찾지 못했다")
        self._close_station_layer(page)

        routes: list[Route] = []
        for origin_row in korean:
            origin = origin_row["code"]
            self._open_departure_layer(page)
            self._click_station(page, "DEP", origin)
            japan_buttons = self._open_japan_arrivals(page)
            if japan_buttons.count() == 0:
                self._close_station_layer(page)
                continue
            arrivals = self._station_rows(japan_buttons)
            japan = [
                row for row in arrivals
                if row["enabled"]
                and row["country"] == "JP"
                and row["onlyOneWay"] != "true"
            ]
            self._airport_rows[origin] = {
                "iata": origin, "name": origin_row["name"], "country": "KR"
            }
            for row in japan:
                destination = row["code"]
                self._airport_rows[destination] = {
                    "iata": destination, "name": row["name"], "country": "JP"
                }
                routes.append(Route(self.carrier, origin, destination))
            self._close_station_layer(page)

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

        page = self._ensure_page()
        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        horizon = today + timedelta(days=self.calendar_days - 1)
        covered_to = today - timedelta(days=1)
        captures: list[RawCapture] = []
        stopped_on_error = False

        for index, search_month in enumerate(
            _calendar_search_months(today, self.calendar_days)
        ):
            intended_from = covered_to + timedelta(days=1)
            intended_to = min(horizon, _month_end(_add_months(search_month, 1)))
            try:
                if index == 0:
                    response = self._select_route_and_wait(page, o, d)
                else:
                    response = self._next_month_and_wait(page)
            except (PlaywrightError, PlaywrightTimeoutError, AdapterError) as exc:
                captures.append(
                    self._transport_capture(
                        o, d, intended_from, horizon,
                        f"실제 Chrome 달력 조작 실패: {type(exc).__name__}: {exc}",
                    )
                )
                stopped_on_error = True
                break

            state = self._calendar_response_state(response)
            if state == "empty":
                # 실제 UI가 월 이동 중 정상적으로 보내는 no-delta 응답이다. 다음
                # 달 버튼을 계속 눌러 이후 데이터 응답이 범위를 메우게 한다.
                log.info(
                    "%s->%s %s 실제 Chrome 달력 data={} (월 이동 계속)",
                    o, d, search_month,
                )
                continue

            capture = self._response_capture(
                response, o, d, intended_from, intended_to
            )
            captures.append(capture)
            if state != "data":
                # HTTP/JSON/응답 구조 오류는 raw를 보존한 뒤 parse가 fail-closed로
                # 정확한 예외를 내도록 더 이동하지 않는다.
                stopped_on_error = True
                break
            covered_to = intended_to
            if covered_to >= horizon:
                break

        if covered_to < horizon and not stopped_on_error:
            captures.append(
                self._transport_capture(
                    o, d, covered_to + timedelta(days=1), horizon,
                    "실제 Chrome 달력 데이터가 수집 기간 끝까지 이어지지 않았다",
                )
            )
        return captures

    def _select_route_and_wait(self, page: Page, o: str, d: str):
        self._open_departure_layer(page)
        self._click_station(page, "DEP", o)
        self._open_japan_arrivals(page)
        with page.expect_response(
            lambda response: response.url == CALENDAR_URL,
            timeout=self.timeout_ms,
        ) as response_info:
            self._click_station(page, "ARR", d)
        response = response_info.value
        page.locator(
            ".flatpickr-calendar:visible .flatpickr-next-month"
        ).wait_for(state="visible", timeout=self.timeout_ms)
        return response

    def _next_month_and_wait(self, page: Page):
        next_month = page.locator(
            ".flatpickr-calendar:visible .flatpickr-next-month"
        )
        if next_month.count() != 1:
            raise AdapterError("제주항공 달력 다음 달 버튼 구조가 바뀌었다")
        with page.expect_response(
            lambda response: response.url == CALENDAR_URL,
            timeout=self.timeout_ms,
        ) as response_info:
            next_month.click()
        return response_info.value

    @staticmethod
    def _calendar_response_state(response) -> str:
        """UI 응답을 data / empty(no-delta) / invalid로만 분류한다."""
        if response.status != 200:
            return "invalid"
        try:
            payload = response.json()
        except (PlaywrightError, json.JSONDecodeError, UnicodeDecodeError):
            return "invalid"
        if not isinstance(payload, dict) or payload.get("code") != "0000":
            return "invalid"
        data = payload.get("data")
        if data == {}:
            return "empty"
        if not isinstance(data, dict) or not isinstance(data.get("lowfares"), dict):
            return "invalid"
        markets = data["lowfares"].get("lowFareDateMarkets")
        return "data" if isinstance(markets, list) and markets else "invalid"

    def _capture_common(
        self, o: str, d: str, date_from: date, date_to: date
    ) -> dict:
        return dict(
            carrier=self.carrier,
            endpoint="calendar_rt",
            captured_at=_utc_now(),
            request_url=CALENDAR_URL,
            request_method="POST",
            req_origin=o,
            req_destination=d,
            req_trip_type="RT",
            req_pos="KOR",
            req_currency="KRW",
            req_date_from=date_from.isoformat(),
            req_date_to=date_to.isoformat(),
            parser_version=self.parser_version,
        )

    def _response_capture(self, response, o: str, d: str,
                          date_from: date, date_to: date) -> RawCapture:
        common = self._capture_common(o, d, date_from, date_to)
        try:
            body = response.body()
        except PlaywrightError as exc:
            return RawCapture(
                **common,
                request_body=response.request.post_data,
                http_status=response.status,
                content_type=response.headers.get("content-type"),
                transport_error=f"응답 본문 읽기 실패: {type(exc).__name__}: {exc}",
            )
        return RawCapture(
            **common,
            request_body=response.request.post_data,
            http_status=response.status,
            content_type=response.headers.get("content-type"),
            body=body,
        )

    def _transport_capture(self, o: str, d: str, date_from: date, date_to: date,
                           error: str) -> RawCapture:
        return RawCapture(
            **self._capture_common(o, d, date_from, date_to),
            transport_error=error,
        )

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

    @staticmethod
    def _validate_request_body(cap: RawCapture) -> None:
        if not isinstance(cap.request_body, str):
            raise ParseError("제주항공 달력 실제 POST 본문이 없다")
        try:
            form = parse_qs(cap.request_body, strict_parsing=True)
            raw_calendar = form["lowestFareCalendar"]
            if len(raw_calendar) != 1:
                raise ValueError("lowestFareCalendar 중복")
            request = json.loads(raw_calendar[0])
            routes = request["tripRoute"]
            passengers = request["passengers"]
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ParseError("제주항공 달력 실제 POST 본문 구조가 다르다") from exc
        expected = [
            (cap.req_origin, cap.req_destination),
            (cap.req_destination, cap.req_origin),
        ]
        try:
            wire = [
                (route["originAirport"], route["destinationAirport"])
                for route in routes
            ]
            search_dates = [route["searchStartDate"] for route in routes]
        except (KeyError, TypeError) as exc:
            raise ParseError("제주항공 달력 실제 POST tripRoute 구조가 다르다") from exc
        if wire != expected:
            raise ParseError(f"제주항공 달력 요청 req != wire: 요청={expected}, wire={wire}")
        if len(search_dates) != 2 or len(set(search_dates)) != 1:
            raise ParseError(f"제주항공 달력 실제 POST 시작 월이 다르다: {search_dates}")
        try:
            date.fromisoformat(search_dates[0])
        except (TypeError, ValueError) as exc:
            raise ParseError(f"제주항공 달력 실제 POST 시작일={search_dates[0]!r}") from exc
        if passengers != [{"type": "ADT", "count": "1"}]:
            raise ParseError(f"제주항공 달력 실제 POST 승객={passengers!r}")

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
        self._validate_request_body(cap)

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
        expected_dates = set()
        try:
            current = date.fromisoformat(cap.req_date_from)
            end = date.fromisoformat(cap.req_date_to)
        except ValueError as exc:
            raise ParseError(
                f"제주항공 달력 요청 날짜 범위가 잘못됐다: "
                f"{cap.req_date_from}..{cap.req_date_to}"
            ) from exc
        if current > end:
            raise ParseError(
                f"제주항공 달력 요청 날짜 범위가 역전됐다: "
                f"{cap.req_date_from}..{cap.req_date_to}"
            )
        while current <= end:
            expected_dates.add(current.isoformat())
            current += timedelta(days=1)
        for direction in expected:
            actual_dates = {
                row.travel_date
                for row in rows
                if (row.origin, row.destination) == direction
            }
            if actual_dates != expected_dates:
                missing = sorted(expected_dates - actual_dates)[:3]
                extra = sorted(actual_dates - expected_dates)[:3]
                raise ParseError(
                    f"제주항공 달력 날짜 범위 불완전 {direction}: "
                    f"missing={missing}, extra={extra}"
                )
        if all(retained_no_flights):
            raise NoServiceError(
                f"{cap.req_origin}->{cap.req_destination} {cap.req_date_from}..{cap.req_date_to}: "
                "모든 달력 행 noFlights=true"
            )
        return rows
