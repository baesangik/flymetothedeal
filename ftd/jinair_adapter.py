"""진에어 한국발 일본 왕복 달력 어댑터.

화면 표시 일반 Chrome으로 예약 페이지를 연다(:mod:`ftd.browser`). 수집 노선은
중앙 문서에서 읽고, 가격 JSON은 **그 페이지 안에서**
``fetch``로 받는다. Playwright의 ``context.request``는 쓰지 않는다 — 그건
드라이버(Node)가 보내는 별개의 HTTP라서, Cloudflare를 통과하려고 정상 Chrome을
띄운 의미가 정작 가격 요청에서 사라진다.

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

응답은 **파는 날짜만** 담는다. 2026-09-09 ICN->KIX 실측은 180일 창에 176개,
2026-09-10 실측은 오늘(0910) 다음이 0912로 0911이 통째로 빠져 있었다. 빠진 날을
그냥 버리면 "그날은 안 판다"와 "우리가 못 받았다"가 구분되지 않으므로,
요청 창 안에서 응답에 없는 날짜는 ``amount=None`` 행으로 남기고
``extras.absent_from_calendar=true``로 근거를 적는다(항공사가 null을 준 게
아니라 목록에 없었다는 뜻).

요청 창은 하한이다. 달력이 창보다 하루 더 멀리 오기도 하므로(실측 2026-09-10
KIX->ICN 귀국 달력은 2027-03-09까지) 뒤로 넘친 날짜는 버리지 않고 그대로 남긴다.
반대로 창 앞(과거)은 온 적이 없어서 fail-closed 대상이다.
"""

from __future__ import annotations

import json
import logging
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
    NoServiceError,
    ParseError,
    PriceObs,
    RawCapture,
    Route,
    assert_parsable,
    capture_fields,
    require_supported,
)
from ftd.browser import (
    BotChallengeError,
    ChromeAdapter,
    Overlay,
    UnsupportedRequest,
    describe_click_blocker,
    looks_like_challenge,
    request_in_page,
)

BOOKING_URL = "https://www.jinair.com/booking/index"
FARE_ROOT = "https://fare.jinair.com"
DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "data" / "jinair-browser"
CALENDAR_DAYS = 180

#: 달력이 요청 창의 양 끝에 닿았는지 볼 때 허용하는 여유(일).
#: 실측 편차는 0~1일이었다. 중간의 미판매 구멍은 정상이지만, 응답이 앞뒤로
#: 통째로 잘려 오는 것(구조 변화/부분 응답)은 이 여유를 넘어간다.
CALENDAR_EDGE_SLACK_DAYS = 7

#: 요청 창 시작보다 앞선 날짜를 며칠까지 "지난 날이 남은 것"으로 볼지.
#: 2026-12-24 실측: PUS->FUK 정적 JSON이 04:15 KST에 새로 만들어진 뒤에도 전날
#: (12-23) 항목을 갖고 있었다. 이보다 오래된 날짜가 오면 멈춘 파일로 보고 중단한다.
CALENDAR_PAST_DAYS = 1

_DATE_KEY = re.compile(r"\d{8}\Z")

log = logging.getLogger("ftd.jinair")

#: 공항 선택 레이어. 처음 열 때 DOM에 생기고 그다음부터는 ``show`` 클래스로
#: 토글된다. 열려 있는 동안 ``position: fixed``, ``z-index: 100``으로 **화면
#: 전체**를 덮는다.
AIRPORT_LAYER = "#layer--select-airport-layer"
#: 출발지 선택 뒤 사이트가 공항 레이어를 다시 여는 것을 기다리는 시간.
#: 2026-12-22 실측 재등장 시점은 0.3~0.8초.
AIRPORT_LAYER_REOPEN_MS = 3_000
#: 상단 고정 공지 티커. 2026-09-10 실측: ``position: fixed``, ``z-index: 105``,
#: body 직속, 화면 맨 위 40px을 덮는다. 닫기 버튼의 onclick이 ``hideTopNotice()``다.
TOP_NOTICE_CLOSE = "#topNotice button[onclick^='hideTopNotice']"

__all__ = [
    "BotChallengeError",
    "JinAirAdapter",
    "UnsupportedRequest",
    "BOOKING_URL",
    "FARE_ROOT",
    "CALENDAR_DAYS",
]


def offered_from_layers(korean: list[dict], japan_by_origin: dict[str, list[dict]],
                        carrier: str = "LJ") -> tuple[list[Route], dict]:
    """공항 레이어에서 읽은 한국 출발지와 출발지별 일본 도착지로 노선을 만든다(순수함수)."""
    origin_rows = {row["code"]: row for row in korean if row["enabled"]}
    routes: list[Route] = []
    airports: dict[str, dict] = {}
    for origin, japan in sorted(japan_by_origin.items()):
        origin_row = origin_rows.get(origin)
        if origin_row is None:
            raise AdapterError(f"진에어 출발지 {origin}가 한국 공항 목록에 없다")
        for row in japan:
            if not row["enabled"]:
                continue
            routes.append(Route(carrier, origin, row["code"]))
            airports[origin] = {"iata": origin, "name": origin_row["name"], "country": "KR"}
            airports[row["code"]] = {"iata": row["code"], "name": row["name"], "country": "JP"}
    return routes, airports


class JinAirAdapter(ChromeAdapter):
    """진에어 왕복 달력 수집기.

    화면 표시 Chrome과 지속 프로필만 지원한다. headless 옵션은 없다.
    ``profile_dir=None``은 브라우저를 쓰지 않는 파서 전용 인스턴스다.
    진에어가 CAPTCHA나 Cloudflare 확인 화면을 내면 :class:`BotChallengeError`로
    즉시 중단한다. 자동 통과나 브라우저 지문 은폐는 하지 않는다.
    """

    carrier = "LJ"
    parser_version = "jinair-calendar-3"

    label = "진에어"
    booking_url = BOOKING_URL
    overlays = (Overlay(TOP_NOTICE_CLOSE, "상단 공지 티커"),)

    def __init__(
        self,
        *,
        profile_dir: Path | str | None = DEFAULT_PROFILE,
        channel: str = "chrome",
        timeout_ms: int = 30_000,
    ):
        super().__init__(profile_dir=profile_dir, channel=channel, timeout_ms=timeout_ms)

    # ------------------------------------------------------------------
    # 정상 브라우저 세션 / 공항 메타데이터
    # ------------------------------------------------------------------

    def _ready_locator(self, page: Page):
        return page.locator("#tab-round-trip-button")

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
        """공항 선택 레이어를 연다.

        레이어는 열려 있는 동안 화면 전체를 덮는 fixed 요소다. 그래서 이미 열린
        상태에서 그 아래의 출발지/도착지 버튼을 누르면 레이어 자신이 클릭을
        가로채고, 30초를 기다리다 죽는다(2026-09-10 실패 로그). 열려 있으면
        누르지 말고 먼저 닫는다. 어느 필드를 위한 레이어인지 알 수 없으므로
        그대로 재사용하지 않는다.

        공지 티커(z-index 105)는 레이어보다도 위에 있어서 매번 확인한다.
        """
        layer = page.locator(AIRPORT_LAYER)
        if layer.count() and layer.is_visible():
            self._close_airport_layer(layer)
        self._dismiss_overlays(page)
        try:
            button.click()
        except PlaywrightTimeoutError as exc:
            blocker = describe_click_blocker(page, button)
            raise AdapterError(
                f"진에어 공항 선택 버튼을 누르지 못했다"
                + (f" — {blocker}이(가) 덮고 있다" if blocker else "")
            ) from exc
        try:
            layer.wait_for(state="visible", timeout=2_000)
        except PlaywrightTimeoutError:
            # 진에어 UI는 첫 클릭이 포커스만 주는 경우가 있다. 다만 그 사이에
            # 레이어가 늦게 떴다면 두 번째 클릭은 레이어가 가로챈다. 아직 닫혀
            # 있을 때만 다시 누른다.
            if not layer.is_visible():
                button.click()
            layer.wait_for(state="visible", timeout=self.timeout_ms)
        self._session.assert_no_challenge("진에어")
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

    def _discover_offered_routes(self) -> list[Route]:
        """공항 선택 레이어에서 한국→일본 노선을 읽는다.

        한국 출발지를 하나씩 고른 뒤 도착지 레이어의 일본 구획을 읽는다. 레이어만
        열고 닫으므로 가격 JSON 요청은 발생하지 않는다.
        """
        page = self._ensure_page()
        origin_button, _ = self._itinerary_buttons(page)
        layer = self._open_airport_layer(origin_button, page)
        korean = self._country_airports(layer)["한국"]
        self._close_airport_layer(layer)

        japan_by_origin: dict[str, list[dict]] = {}
        for origin in [row["code"] for row in korean if row["enabled"]]:
            origin_button, _ = self._itinerary_buttons(page)
            layer = self._open_airport_layer(origin_button, page)
            self._click_airport(layer, origin)
            layer.wait_for(state="hidden", timeout=self.timeout_ms)
            # 2026-12-22 실측: 출발지를 고르면 레이어가 0.3~0.8초 닫혔다가
            # 사이트가 도착지용으로 스스로 다시 연다. 닫힌 틈에 도착지 버튼을
            # 누르면 다시 뜬 레이어가 클릭을 가로채 30초 뒤 죽는다. 다시 뜨는지
            # 잠깐 기다렸다가 _open_airport_layer가 닫고 새로 열게 한다.
            try:
                layer.wait_for(state="visible", timeout=AIRPORT_LAYER_REOPEN_MS)
            except PlaywrightTimeoutError:
                pass

            _, destination_button = self._itinerary_buttons(page)
            layer = self._open_airport_layer(destination_button, page)
            japan_by_origin[origin] = self._country_airports(layer)["일본"]
            self._close_airport_layer(layer)
        routes, airports = offered_from_layers(korean, japan_by_origin, self.carrier)
        self._airport_rows.update(airports)
        return routes

    # ------------------------------------------------------------------
    # 가격 fetch / 순수 parse
    # ------------------------------------------------------------------

    def fetch(self, o: str, d: str, trip_type: str, pos: str) -> list[RawCapture]:
        require_supported(self, o, d, trip_type, pos, label=self.label)

        page = self._ensure_page()
        # 진에어 UI도 목적지를 선택하는 순간 아래 두 URL을 모두 선조회한다.
        # 두 번째 d->o URL은 별도의 역방향 왕복 검색이 아니라, 이 o->d 왕복에서
        # 출국일 선택 후 귀국일 달력을 그릴 때 쓰는 RT_IN payload다. 출국일을
        # 하나씩 클릭하거나 날짜마다 다시 요청할 필요가 없다.
        captures = [
            self._request_capture(page, o, d, "calendar_rt_out"),
        ]
        if captures[0].http_status in (403, 429) or (
            captures[0].body and looks_like_challenge(captures[0].body.decode("utf-8", "ignore"))
        ):
            return captures
        # URL 및 정규화 가격 행의 구간 방향은 실제 귀국편인 d->o로 기록한다.
        # 예약 문맥상의 역할은 endpoint="calendar_rt_in"으로 구분한다.
        captures.append(self._request_capture(page, d, o, "calendar_rt_in"))
        return captures

    def _request_capture(self, page: Page, o: str, d: str, endpoint: str) -> RawCapture:
        url = f"{FARE_ROOT}/{o}{d}/RT/KOR/KRW/totalamounts.json"
        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        common = capture_fields(
            self, endpoint=endpoint, request_url=url, o=o, d=d,
            date_from=today, date_to=today + timedelta(days=CALENDAR_DAYS - 1),
        )
        try:
            response = request_in_page(page, url, timeout_ms=self.timeout_ms)
            return RawCapture(
                **common,
                http_status=response.status,
                content_type=response.headers.get("content-type"),
                body=response.body(),
            )
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            return RawCapture(**common, transport_error=f"{type(exc).__name__}: {exc}")

    def parse(self, cap: RawCapture) -> list[PriceObs]:
        assert_parsable(cap, {"calendar_rt_out", "calendar_rt_in"}, label=self.label)

        try:
            payload = json.loads(cap.body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ParseError("진에어 달력 응답이 JSON이 아니다") from exc
        if not isinstance(payload, list):
            raise ParseError(f"진에어 달력 최상위가 list가 아니다: {type(payload).__name__}")
        if not payload:
            # 이 route-specific endpoint의 정상 스키마에서 []는 판매일 0건의 명시다.
            raise NoServiceError(f"{cap.req_origin}->{cap.req_destination}: 가격 배열 []")

        window_from, window_to = self._request_window(cap)
        row_trip_type = "RT_OUT" if cap.endpoint == "calendar_rt_out" else "RT_IN"
        priced: dict[str, int] = {}
        for index, item in enumerate(payload):
            if not isinstance(item, dict) or len(item) != 1:
                raise ParseError(f"진에어 달력 item[{index}]가 1키 객체가 아니다")
            raw_date, amount = next(iter(item.items()))
            if not isinstance(raw_date, str) or not _DATE_KEY.fullmatch(raw_date):
                raise ParseError(f"진에어 달력 item[{index}] 날짜={raw_date!r}")
            try:
                travel_date = datetime.strptime(raw_date, "%Y%m%d").date()
            except ValueError as exc:
                raise ParseError(f"진에어 달력 item[{index}] 잘못된 날짜={raw_date!r}") from exc
            if travel_date.isoformat() in priced:
                raise ParseError(f"진에어 달력 중복 날짜={travel_date.isoformat()}")
            if travel_date < window_from - timedelta(days=CALENDAR_PAST_DAYS):
                raise ParseError(
                    f"진에어 달력 item[{index}] 날짜 {travel_date.isoformat()}가 "
                    f"요청 창 시작 {window_from.isoformat()}보다 앞이다"
                )
            priced[travel_date.isoformat()] = amount

        # 이미 지난 출발일은 관측으로 남기지 않는다(원본에는 그대로 있다).
        priced = {d: a for d, a in priced.items() if d >= window_from.isoformat()}
        if not priced:
            raise ParseError("진에어 달력에 요청 창 안의 날짜가 하나도 없다")
        self._assert_covers_window(cap, priced, window_from, window_to)

        # 귀국 달력은 출국 달력보다 하루 더 오기도 한다(실측 2026-09-10 KIX->ICN:
        # 2027-03-09). 요청 창은 "최소한 여기까지는 와야 한다"는 하한이고, 응답이
        # 더 멀리 가면 그 날짜도 그대로 남긴다.
        last_row_date = max(window_to, date.fromisoformat(max(priced)))
        rows: list[PriceObs] = []
        current = window_from
        while current <= last_row_date:
            key = current.isoformat()
            listed = key in priced
            rows.append(
                PriceObs(
                    carrier=self.carrier,
                    origin=cap.req_origin,
                    destination=cap.req_destination,
                    travel_date=key,
                    trip_type=row_trip_type,
                    point_of_sale=cap.req_pos,
                    currency=cap.req_currency,
                    price_kind="calendar",
                    amount=priced[key] if listed else None,
                    # 항공사가 null을 준 게 아니라 달력 목록에 그 날짜가 아예
                    # 없었다는 뜻이다. 응답에 있던 값과 절대 섞지 않는다.
                    extras={} if listed else {"absent_from_calendar": True},
                )
            )
            current += timedelta(days=1)
        return rows

    @staticmethod
    def _request_window(cap: RawCapture) -> tuple[date, date]:
        try:
            window_from = date.fromisoformat(cap.req_date_from)
            window_to = date.fromisoformat(cap.req_date_to)
        except (TypeError, ValueError) as exc:
            raise ParseError(
                f"진에어 capture 요청 창이 잘못됐다: {cap.req_date_from}..{cap.req_date_to}"
            ) from exc
        if window_from > window_to:
            raise ParseError(
                f"진에어 capture 요청 창이 역전됐다: {cap.req_date_from}..{cap.req_date_to}"
            )
        return window_from, window_to

    @staticmethod
    def _assert_covers_window(cap: RawCapture, priced: dict[str, int],
                              window_from: date, window_to: date) -> None:
        """달력이 요청 창의 앞 끝에 닿았는지 본다.

        중간이 비는 건 정상이다(그날은 안 판다). 앞이 통째로 잘려 오는 것은
        구조 변화나 부분 응답이므로 fail-closed 대상이다.

        뒤는 노선별 판매 종료일에서 일찍 끝날 수 있다. 2026-12-19 실측:
        ICN->UKB, PUS->CTS 출국 달력은 동계 스케줄 마지막 날(2027-03-27)에서,
        계절 노선 PUS->SHI는 2027-02-28에서 끝났다. 반대 방향과 다른 노선은
        180일 창 끝(06-17)까지 왔다. 응답은 노선별 정적 JSON 한 덩어리라 잘려서
        오면 JSON이 깨진다. 창 끝까지 남는 날은 다른 빈 날과 같이
        ``absent_from_calendar`` 행이 된다.
        """
        slack = timedelta(days=CALENDAR_EDGE_SLACK_DAYS)
        first = date.fromisoformat(min(priced))
        last = date.fromisoformat(max(priced))
        if first > window_from + slack:
            raise ParseError(
                f"진에어 달력이 요청 창을 덮지 않는다 "
                f"({cap.req_origin}->{cap.req_destination}): "
                f"응답 {first.isoformat()}..{last.isoformat()}, "
                f"요청 {window_from.isoformat()}..{window_to.isoformat()}"
            )
