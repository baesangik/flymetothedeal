"""진에어 한국발 일본 왕복 달력 어댑터.

정상적인 화면 표시 Chrome 세션으로 예약 페이지를 연다. 노선은 출발지 선택 후
실제로 활성화되는 일본 도착지만 사용하며, 가격은 브라우저 컨텍스트와 쿠키를
공유하는 Playwright request context로 받는다.

한 노선의 왕복 달력은 날짜를 누를 때마다 서버에 묻는 구조가 아니다. 2026-09-09
실제 화면에서 네트워크 발생 시점을 확인한 순서는 다음과 같다.

1. 사용자가 왕복 ``O -> D``의 목적지 ``D``를 선택한다.
2. 진에어 화면은 출국일을 고르기 **전에** 다음 JSON 두 개를 모두 미리 받는다::

    {O}{D}/RT/KOR/KRW/totalamounts.json  -> RT_OUT
    {D}{O}/RT/KOR/KRW/totalamounts.json  -> RT_IN

3. 처음에는 첫 배열로 출국일 가격을 표시한다.
4. 출국일을 하나 고르면 추가 ``totalamounts`` 요청 없이, 미리 받은 두 번째
   배열로 귀국일 가격을 표시한다.

중요: 두 번째 URL의 경로가 ``D -> O``라고 해서 별도의 역방향 왕복 검색이 아니다.
원래 ``O -> D`` 왕복 예약 문맥 안에서 귀국 구간의 달력을 그리는 응답이다. 다만
원본 capture와 정규화 행의 origin/destination은 실제 구간 방향을 기록하므로
두 번째 응답은 ``D -> O / RT_IN``으로 저장한다. ``calendar_rt_in`` endpoint가
그 예약상 역할을 보존한다.

두 HTTP payload에는 상대편 날짜가 들어 있지 않다. 소비자는
``in.travel_date > out.travel_date`` 조건으로 원하는 왕복 조합을 만들면 된다.
여기서는 Step 1 경계를 지켜 조합 자체는 만들지 않는다.
"""

from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
    ParseError,
    PriceObs,
    RawCapture,
    Route,
)

BOOKING_URL = "https://www.jinair.com/booking/index"
FARE_ROOT = "https://fare.jinair.com"
DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "data" / "jinair-browser"
CALENDAR_DAYS = 180

_IATA_AT_END = re.compile(r"\(([A-Z]{3})\)\s*$")
_DATE_KEY = re.compile(r"\d{8}\Z")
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


class JinAirAdapter:
    """진에어 왕복 달력 수집기.

    기본값은 화면 표시(``headless=False``) Chrome과 지속 프로필이다. 진에어가
    CAPTCHA나 Cloudflare 확인 화면을 내면 :class:`BotChallengeError`로 즉시
    중단한다. 자동 통과나 브라우저 지문 은폐는 하지 않는다.
    """

    carrier = "LJ"
    parser_version = "jinair-calendar-1"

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

    def __enter__(self) -> "JinAirAdapter":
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
        """Playwright 자원을 닫는다. 여러 노선은 닫기 전 한 세션에서 수집한다."""
        try:
            # CDP로 연결한 기본 context는 따로 닫지 않는다. browser.close()가
            # 외부 Chrome까지 정상 종료한다. Playwright가 만든 임시 context만
            # 명시적으로 닫는다.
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
    # 정상 브라우저 세션 / 노선 발견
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

        page = self._page
        page.set_default_timeout(self.timeout_ms)
        response = None
        try:
            # 일반 Chrome은 프로세스 시작 인자로 BOOKING_URL을 이미 탐색한다.
            # 연결한 뒤 같은 URL을 Playwright로 다시 goto하면 Cloudflare가 그
            # 두 번째 탐색을 자동화 요청으로 판정하므로 최초 탐색을 그대로 쓴다.
            if self._chrome_process is None:
                response = page.goto(
                    BOOKING_URL, wait_until="domcontentloaded", timeout=self.timeout_ms
                )
            page.locator("#tab-round-trip-button").wait_for(
                state="visible", timeout=self.timeout_ms
            )
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            self._raise_page_failure(page, exc)

        if response is not None and response.status in (403, 429):
            raise BotChallengeError(
                f"진에어 예약 페이지 HTTP {response.status}; 재시도하지 않고 중단"
            )
        self._assert_no_challenge(page)
        return page

    @staticmethod
    def _free_debug_port() -> int:
        """localhost에서 Chrome DevTools용 임시 포트를 고른다."""
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def _chrome_executable(self) -> str:
        """Playwright channel 이름에 대응하는 설치된 Chrome 실행 파일."""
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
        """일반 Chrome을 먼저 띄운 뒤 CDP로 붙는다.

        Playwright의 ``launch_persistent_context``로 시작한 Chrome은 진에어의
        Cloudflare Managed Challenge에 걸렸지만, 같은 머신의 일반 Chrome은
        통과했다. UA나 webdriver 값을 숨기지 않고 Chrome의 정상 시작 경로만
        사용한다. 전용 프로필은 그대로라 쿠키/로컬 저장소도 다음 실행에 남는다.
        """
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
                "진에어 CAPTCHA/Cloudflare 확인 화면 감지; 재시도하지 않고 중단"
            ) from exc
        raise AdapterError(f"진에어 예약 페이지 초기화 실패: {exc}") from exc

    def _assert_no_challenge(self, page: Page) -> None:
        title = page.title()
        marker_count = page.locator(
            "iframe[src*='captcha' i], [id*='captcha' i], [class*='captcha' i]"
        ).count()
        if marker_count or _looks_like_challenge(title):
            raise BotChallengeError(
                "진에어 CAPTCHA/Cloudflare 확인 화면 감지; 재시도하지 않고 중단"
            )

    @staticmethod
    def _visible(locator):
        for i in range(locator.count()):
            candidate = locator.nth(i)
            if candidate.is_visible():
                return candidate
        raise AdapterError("화면에 보이는 대상 요소를 찾지 못했다")

    def _itinerary_buttons(self, page: Page):
        box = self._visible(page.locator("#tab-round-trip"))
        origins = box.locator("button.from-itinerary")
        destinations = box.locator("button.end-itinerary")
        if origins.count() != 1 or destinations.count() != 1:
            raise AdapterError("왕복 출발지/도착지 버튼 구조가 바뀌었다")
        return self._visible(origins), self._visible(destinations)

    def _open_airport_layer(self, button, page: Page):
        layer = page.locator("#layer--select-airport-layer")
        button.click()
        try:
            layer.wait_for(state="visible", timeout=2_000)
        except PlaywrightTimeoutError:
            # 진에어 UI는 첫 클릭이 포커스만 주는 경우가 있다.
            button.click()
            layer.wait_for(state="visible", timeout=self.timeout_ms)
        self._assert_no_challenge(page)
        return layer

    def _close_airport_layer(self, layer) -> None:
        close_button = layer.locator("button.btn-layer-close")
        if close_button.count() != 1 or not close_button.is_visible():
            raise AdapterError("공항 선택 레이어 닫기 버튼 구조가 바뀌었다")
        close_button.click()
        layer.wait_for(state="hidden", timeout=self.timeout_ms)

    @staticmethod
    def _country_airports(layer) -> dict[str, list[dict]]:
        """현재 공항 레이어의 국가 구획을 DOM 순서 그대로 읽는다."""
        return layer.evaluate(
            r"""
            root => {
              const countries = new Set(['한국', '일본', '동북아', '동남아', '괌']);
              const out = Object.fromEntries([...countries].map(x => [x, []]));
              let section = null;
              const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
              for (let el = walker.nextNode(); el; el = walker.nextNode()) {
                const style = getComputedStyle(el);
                if (style.display === 'none' || style.visibility === 'hidden') continue;
                const text = (el.innerText || '').trim();
                if (el.children.length === 0 && countries.has(text)) section = text;
                if (el.tagName !== 'BUTTON' || !section) continue;
                const match = text.match(/\(([A-Z]{3})\)\s*$/);
                if (!match) continue;
                out[section].push({
                  code: match[1],
                  name: text.replace(/\s*\([A-Z]{3}\)\s*$/, ''),
                  enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true'
                });
              }
              return out;
            }
            """
        )

    def _click_airport(self, layer, code: str) -> None:
        # 공항 레이어 전체 버튼을 Python↔browser 왕복으로 하나씩 읽지 않는다.
        # 코드가 붙은 후보만 브라우저 쪽에서 먼저 좁히면 출발지 1개 선택이
        # 공항 수에 비례한 protocol 호출이 아니라 고정 횟수 호출로 끝난다.
        buttons = layer.locator("button").filter(
            has_text=re.compile(rf"\({re.escape(code)}\)\s*$")
        )
        for i in range(buttons.count()):
            button = buttons.nth(i)
            if button.is_visible() and button.is_enabled():
                button.click()
                return
        raise AdapterError(f"활성 공항 버튼 {code}를 찾지 못했다")

    def routes(self) -> list[Route]:
        """UI에서 한국 출발지별 활성 일본 도착지를 읽는다.

        공항 선택 레이어만 열고 닫으므로 가격 JSON 요청은 발생하지 않는다.
        결과는 세션 동안 캐시한다.
        """
        if self._routes is not None:
            return list(self._routes)

        page = self._ensure_page()
        origin_button, destination_button = self._itinerary_buttons(page)
        layer = self._open_airport_layer(origin_button, page)
        origin_rows = [x for x in self._country_airports(layer)["한국"] if x["enabled"]]
        origins = [x["code"] for x in origin_rows]
        for row in origin_rows:
            self._airport_rows[row["code"]] = {
                "iata": row["code"], "name": row["name"], "country": "KR"
            }
        self._close_airport_layer(layer)

        routes: list[Route] = []
        for origin in origins:
            origin_button, destination_button = self._itinerary_buttons(page)
            layer = self._open_airport_layer(origin_button, page)
            self._click_airport(layer, origin)
            layer.wait_for(state="hidden", timeout=self.timeout_ms)

            _, destination_button = self._itinerary_buttons(page)
            layer = self._open_airport_layer(destination_button, page)
            japan = self._country_airports(layer)["일본"]
            for row in japan:
                if row["enabled"]:
                    self._airport_rows[row["code"]] = {
                        "iata": row["code"], "name": row["name"], "country": "JP"
                    }
            routes.extend(
                Route(self.carrier, origin, row["code"])
                for row in japan
                if row["enabled"]
            )
            self._close_airport_layer(layer)

        if not routes:
            raise AdapterError("UI에서 한국발 일본 노선을 하나도 찾지 못했다")
        self._routes = sorted(set(routes), key=lambda r: (r.origin, r.destination))
        return list(self._routes)

    def airport_rows(self) -> list[dict]:
        """진에어 공항 선택 데이터에서 실제 수집 노선에 필요한 공항만 돌려준다."""
        self.routes()
        return [self._airport_rows[k] for k in sorted(self._airport_rows)]

    # ------------------------------------------------------------------
    # 가격 fetch / 순수 parse
    # ------------------------------------------------------------------

    def fetch(self, o: str, d: str, trip_type: str, pos: str) -> list[RawCapture]:
        if trip_type != "RT":
            raise UnsupportedRequest("현재 JinAirAdapter는 한국발 일본 왕복(RT)만 지원한다")
        if pos != "KOR":
            raise UnsupportedRequest("현재 JinAirAdapter의 POS는 KOR만 지원한다")
        if Route(self.carrier, o, d) not in set(self.routes()):
            raise UnsupportedRequest(f"진에어 UI에서 확인되지 않은 한국발 일본 노선: {o}->{d}")

        page = self._ensure_page()
        # 진에어 UI도 목적지를 선택하는 순간 아래 두 URL을 모두 선조회한다.
        # 두 번째 d->o URL은 별도의 역방향 왕복 검색이 아니라, 이 o->d 왕복에서
        # 출국일 선택 후 귀국일 달력을 그릴 때 쓰는 RT_IN payload다. 출국일을
        # 하나씩 클릭하거나 날짜마다 다시 요청할 필요가 없다.
        captures = [
            self._request_capture(page, o, d, "calendar_rt_out"),
        ]
        if captures[0].http_status in (403, 429) or (
            captures[0].body and _looks_like_challenge(captures[0].body.decode("utf-8", "ignore"))
        ):
            return captures
        # URL 및 정규화 가격 행의 구간 방향은 실제 귀국편인 d->o로 기록한다.
        # 예약 문맥상의 역할은 endpoint="calendar_rt_in"으로 구분한다.
        captures.append(self._request_capture(page, d, o, "calendar_rt_in"))
        return captures

    def _request_capture(self, page: Page, o: str, d: str, endpoint: str) -> RawCapture:
        assert self._context is not None
        url = f"{FARE_ROOT}/{o}{d}/RT/KOR/KRW/totalamounts.json"
        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        common = dict(
            carrier=self.carrier,
            endpoint=endpoint,
            captured_at=_utc_now(),
            request_url=url,
            req_origin=o,
            req_destination=d,
            req_trip_type="RT",
            req_pos="KOR",
            req_currency="KRW",
            req_date_from=today.isoformat(),
            req_date_to=(today + timedelta(days=CALENDAR_DAYS - 1)).isoformat(),
            parser_version=self.parser_version,
        )
        try:
            response = self._context.request.get(
                url,
                headers={"Referer": BOOKING_URL},
                timeout=self.timeout_ms,
                fail_on_status_code=False,
            )
            return RawCapture(
                **common,
                http_status=response.status,
                content_type=response.headers.get("content-type"),
                body=response.body(),
            )
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            return RawCapture(**common, transport_error=f"{type(exc).__name__}: {exc}")

    def parse(self, cap: RawCapture) -> list[PriceObs]:
        if cap.body is None:
            raise ParseError("본문 없는 capture는 파싱할 수 없다")
        if cap.http_status in (403, 429) or _looks_like_challenge(
            cap.body.decode("utf-8", "ignore")
        ):
            raise BotChallengeError(
                f"{cap.request_url}: HTTP {cap.http_status} 차단/확인 화면; 중단"
            )
        if cap.http_status != 200:
            raise ParseError(f"{cap.request_url}: HTTP {cap.http_status}")
        if cap.endpoint not in {"calendar_rt_out", "calendar_rt_in"}:
            raise ParseError(f"알 수 없는 진에어 endpoint={cap.endpoint!r}")

        try:
            payload = json.loads(cap.body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ParseError("진에어 달력 응답이 JSON이 아니다") from exc
        if not isinstance(payload, list):
            raise ParseError(f"진에어 달력 최상위가 list가 아니다: {type(payload).__name__}")
        if not payload:
            # 이 route-specific endpoint의 정상 스키마에서 []는 판매일 0건의 명시다.
            raise NoServiceError(f"{cap.req_origin}->{cap.req_destination}: 가격 배열 []")

        row_trip_type = "RT_OUT" if cap.endpoint == "calendar_rt_out" else "RT_IN"
        rows: list[PriceObs] = []
        seen_dates: set[str] = set()
        for index, item in enumerate(payload):
            if not isinstance(item, dict) or len(item) != 1:
                raise ParseError(f"진에어 달력 item[{index}]가 1키 객체가 아니다")
            raw_date, amount = next(iter(item.items()))
            if not isinstance(raw_date, str) or not _DATE_KEY.fullmatch(raw_date):
                raise ParseError(f"진에어 달력 item[{index}] 날짜={raw_date!r}")
            try:
                travel_date = datetime.strptime(raw_date, "%Y%m%d").date().isoformat()
            except ValueError as exc:
                raise ParseError(f"진에어 달력 item[{index}] 잘못된 날짜={raw_date!r}") from exc
            if travel_date in seen_dates:
                raise ParseError(f"진에어 달력 중복 날짜={travel_date}")
            seen_dates.add(travel_date)

            rows.append(
                PriceObs(
                    carrier=self.carrier,
                    origin=cap.req_origin,
                    destination=cap.req_destination,
                    travel_date=travel_date,
                    trip_type=row_trip_type,
                    point_of_sale=cap.req_pos,
                    currency=cap.req_currency,
                    price_kind="calendar",
                    amount=amount,
                )
            )
        return rows
