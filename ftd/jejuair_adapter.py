"""제주항공 한국발 일본 왕복 달력 어댑터.

화면 표시 일반 Chrome을 띄우고 CDP로 연결한다(:mod:`ftd.browser`). 노선은 메인
왕복 예약 카드의 공항 선택창에서 발견하고, 가격은 날짜 레이어의 달력이 보낸
``searchlowestFareCalendar.json`` 응답을 그대로 캡처한다.

한 응답이 두 달을 덮는다
------------------------

2026-09-10 실측(ICN->KIX)으로 확인한 응답 규칙이다.

* 요청 본문의 ``searchStartDate``는 **달력이 지금 보여주는 첫 달의 1일**이다.
* 응답은 ``[max(searchStartDate, 오늘-2일) .. searchStartDate 다음 달의 말일]``을
  덮는다. 방향(O->D, D->O) 두 개가 한 응답에 함께 온다.
* 창 앞쪽에 며칠이 더 붙어 오기도 한다(실측: ``2027-01-01`` 응답에 ``2026-12-31``
  이 하나 붙었다). 그 날짜는 앞 capture가 이미 덮었으므로 파서가 버린다. 반대로
  창 뒤로 넘치는 건 본 적이 없어서 fail-closed 대상이다.

  =================  =========================  ====
  searchStartDate    응답 범위(ICN->KIX)        일수
  =================  =========================  ====
  2026-09-01         2026-09-08 .. 2026-10-31   54
  2026-11-01         2026-11-01 .. 2026-12-31   61
  2027-01-01         2027-01-01 .. 2027-02-28   59
  =================  =========================  ====

달력의 "다음 달" 화살표는 한 달씩만 움직이므로 그것만 누르면 두 달치를 받아놓고
한 달만 쓰게 된다(요청이 정확히 두 배다). 그래서 **날짜를 두 달 뒤로 다시
선택**한 뒤 화면이 스스로 재조회하게 한다. 진에어/트리니티와 같은 방식으로
사이트 자체 함수(``searchlowestFareCalendar``)를 호출하며, 요청을 보내는 주체는
실제 Chrome이다. 180일이면 노선당 4회로 끝난다.

localStorage 캐시
-----------------

사이트는 응답을 ``lowfareCalendar_<pax>_<searchStartDate>_<O>_<D>/...`` 키로
localStorage에 60분간 캐시하고, **캐시가 있으면 요청 자체를 보내지 않는다**
(``airport.js``의 ``getLocalStorageWithExpireTime`` 분기). 프로필이 지속되므로
노선 사이/실행 사이에 캐시가 남아 응답을 영영 기다리게 된다. 매 요청 전에
그 키들을 지운다.

캡처 창의 근거
--------------

``req_date_from``/``req_date_to``는 루프 카운터가 아니라 **실제 POST 본문의
``searchStartDate``** 에서 만든다(``S`` .. ``S+1개월의 말일``). 파서는 그 창을
응답과 대조하므로, fetch가 창을 잘못 상상해도 raw에 거짓 창이 박히는 일이 없다.

빈 응답
-------

``code:"0000"`` 인데 ``data:{}`` 인 응답은 사이트 자체 주석이 "조회 결과가 없으면
data.data가 빈 객체({})로 내려온다"고 적어둔 명시적 결과 없음이다. 이 경우도 raw로
저장하고 파서가 :class:`NoServiceError`를 던진다(러너가 ``is_operating=0``으로
기록하고 계속). 저장하지 않으면 나중에 왜 비었는지 조사할 방법이 없다.

한 데이터 응답에 양방향이 들어가도 raw_capture는 응답 1회당 1행 원칙을 지킨다.
러너는 파싱된 실제 방향별로 route_snapshot을 나눠 기록한다.
"""

from __future__ import annotations

import json
import re
from calendar import monthrange
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs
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
    Route,
)
from ftd.browser import (
    BotChallengeError,
    ChromeSession,
    UnsupportedRequest,
    looks_like_challenge,
    utc_now as _utc_now,
)

BOOKING_URL = "https://www.jejuair.net/ko/main/base/index.do#a"
CALENDAR_URL = (
    "https://sec.jejuair.net/ko/ibe/booking/searchlowestFareCalendar.json"
)
DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "data" / "jejuair-browser"
CALENDAR_DAYS = 180
#: 응답 1회가 덮는 달 수. 그래서 검색 월도 이 간격으로 건너뛴다.
MONTHS_PER_RESPONSE = 2

_IATA = re.compile(r"[A-Z]{3}\Z")
_DATE_TIME = re.compile(r"(\d{4}-\d{2}-\d{2})T.*\Z")
_COMPACT_DATE = re.compile(r"\d{8}\Z")

__all__ = [
    "BotChallengeError",
    "JejuAirAdapter",
    "UnsupportedRequest",
    "BOOKING_URL",
    "CALENDAR_URL",
    "CALENDAR_DAYS",
]


def _month_start(value: date) -> date:
    return value.replace(day=1)


def _add_months(value: date, months: int) -> date:
    index = value.year * 12 + value.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _month_end(value: date) -> date:
    return value.replace(day=monthrange(value.year, value.month)[1])


def _window_for(search_start: date) -> tuple[date, date]:
    """``searchStartDate`` 하나가 덮는 범위(그 달 1일 ~ 다음 달 말일)."""
    return search_start, _month_end(_add_months(search_start, MONTHS_PER_RESPONSE - 1))


def _calendar_search_months(today: date, days: int = CALENDAR_DAYS) -> list[date]:
    """방문할 검색 월. 응답 1회가 두 달을 덮으므로 두 달씩 건너뛴다."""
    if days <= 0:
        raise ValueError("calendar days는 양수여야 한다")
    horizon = today + timedelta(days=days - 1)
    months: list[date] = []
    search_month = _month_start(today)
    while True:
        months.append(search_month)
        if _window_for(search_month)[1] >= horizon:
            break
        search_month = _add_months(search_month, MONTHS_PER_RESPONSE)
    return months


class JejuAirAdapter:
    """제주항공 한국 POS/KRW 한국발 일본 왕복 달력 수집기.

    화면 표시 Chrome과 지속 프로필만 지원한다. headless 옵션은 없다.
    ``profile_dir=None``은 브라우저를 쓰지 않는 파서 전용 인스턴스다.
    """

    carrier = "7C"
    parser_version = "jejuair-calendar-3"
    #: 요청한 노선 방향에 해당하는 endpoint.
    primary_endpoint = "calendar_rt"

    def __init__(
        self,
        *,
        profile_dir: Path | str | None = DEFAULT_PROFILE,
        channel: str = "chrome",
        timeout_ms: int = 30_000,
        calendar_days: int = CALENDAR_DAYS,
    ):
        self.profile_dir = None if profile_dir is None else Path(profile_dir)
        self.channel = channel
        self.timeout_ms = timeout_ms
        self.calendar_days = calendar_days
        self._session: ChromeSession | None = None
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
        if self._session is not None:
            self._session.close()
            self._session = None

    # ------------------------------------------------------------------
    # 정상 Chrome 세션
    # ------------------------------------------------------------------

    def _ensure_page(self) -> Page:
        if self._session is not None and self._session.is_open():
            return self._session.page

        if self.profile_dir is None:
            raise AdapterError(
                "JejuAirAdapter(profile_dir=None)은 파서 전용이다. 수집하려면 "
                "실제 Chrome 프로필 경로가 필요하다."
            )
        self._session = ChromeSession(
            profile_dir=self.profile_dir,
            start_url=BOOKING_URL,
            channel=self.channel,
            timeout_ms=self.timeout_ms,
        )
        page = self._session.start()
        try:
            page.get_by_text("항공권 예매", exact=True).first.wait_for(
                state="visible", timeout=self.timeout_ms
            )
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            self._session.raise_page_failure("제주항공", exc)
        self._session.assert_no_challenge("제주항공")
        self._dismiss_optional_popup(page)
        return page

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
    # 달력 fetch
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
        captures: list[RawCapture] = []
        covered_to: date | None = None
        stopped_on_error = False

        for index, search_month in enumerate(
            _calendar_search_months(today, self.calendar_days)
        ):
            try:
                self._clear_calendar_cache(page)
                if index == 0:
                    response = self._select_route_and_wait(page, o, d)
                else:
                    response = self._reselect_month_and_wait(page, search_month)
            except (PlaywrightError, PlaywrightTimeoutError, AdapterError) as exc:
                start = search_month if covered_to is None else covered_to + timedelta(days=1)
                captures.append(
                    self._transport_capture(
                        o, d, start, horizon,
                        f"실제 Chrome 달력 조작 실패: {type(exc).__name__}: {exc}",
                    )
                )
                stopped_on_error = True
                break

            # 창은 루프가 아니라 실제로 나간 요청에서 읽는다.
            wire_start = self._request_search_start(response)
            if wire_start != search_month:
                captures.append(
                    self._transport_capture(
                        o, d, search_month, horizon,
                        f"제주항공 달력이 다른 달을 조회했다: 요청={search_month}, "
                        f"wire={wire_start}",
                    )
                )
                stopped_on_error = True
                break

            window_from, window_to = _window_for(wire_start)
            capture = self._response_capture(response, o, d, window_from, window_to)
            captures.append(capture)

            state = self._calendar_response_state(response)
            if state == "invalid":
                # HTTP/JSON/응답 구조 오류는 raw를 보존한 뒤 parse가 fail-closed로
                # 정확한 예외를 내도록 더 이동하지 않는다.
                stopped_on_error = True
                break
            # state == "empty"도 "이 창에는 결과 없음"이라는 항공사의 명시다.
            # 창은 덮은 것으로 보고 다음 달로 넘어간다(파서가 NoService로 남긴다).
            covered_to = window_to
            if covered_to >= horizon:
                break

        if not stopped_on_error and (covered_to is None or covered_to < horizon):
            start = today if covered_to is None else covered_to + timedelta(days=1)
            captures.append(
                self._transport_capture(
                    o, d, start, horizon,
                    "실제 Chrome 달력 데이터가 수집 기간 끝까지 이어지지 않았다",
                )
            )
        return captures

    @staticmethod
    def _clear_calendar_cache(page: Page) -> int:
        """사이트가 요청을 건너뛰게 만드는 달력 localStorage 캐시를 지운다."""
        return page.evaluate(
            """() => {
                 const keys = Object.keys(localStorage)
                   .filter(k => k.startsWith('lowfareCalendar_'));
                 keys.forEach(k => localStorage.removeItem(k));
                 return keys.length;
               }"""
        )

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

    def _reselect_month_and_wait(self, page: Page, search_month: date):
        """날짜를 ``search_month``로 다시 선택하고 화면이 재조회하게 한다.

        달력의 "다음 달" 화살표는 한 달씩만 움직이므로 두 달치를 받아놓고 한 달만
        쓰게 된다. 사이트의 ``searchlowestFareCalendar``는 요청 월을 **달력이 지금
        보여주는 첫 달**(``.yearMonthContainer`` 첫 항목)에서 읽으므로, 날짜를
        목표 월로 옮긴 뒤 사이트 자체 함수를 부른다. 요청을 보내는 것은 실제
        Chrome이다.
        """
        with page.expect_response(
            lambda response: response.url == CALENDAR_URL,
            timeout=self.timeout_ms,
        ) as response_info:
            shown = page.evaluate(
                """target => {
                     if (typeof searchlowestFareCalendar !== 'function') {
                       throw new Error('searchlowestFareCalendar가 없다');
                     }
                     const boxes = document.querySelectorAll('.yearMonthContainer');
                     if (!boxes.length) throw new Error('yearMonthContainer가 없다');
                     const wrapper = boxes[0].closest('.flatpickr-wrapper');
                     const input = wrapper && wrapper.querySelector('input.flatpickr-input');
                     const fp = input && input._flatpickr;
                     if (!fp) throw new Error('flatpickr 인스턴스를 찾지 못했다');
                     fp.jumpToDate(target, false);
                     fp.redraw();
                     const box = document.querySelectorAll('.yearMonthContainer')[0];
                     const year = box.querySelector('.year').textContent.trim();
                     const month = box.querySelector('.month').textContent.trim();
                     const shown = year + '-' + month.padStart(2, '0') + '-01';
                     if (shown !== target) return shown;
                     searchlowestFareCalendar('DEP');
                     return shown;
                   }""",
                search_month.isoformat(),
            )
            if shown != search_month.isoformat():
                raise AdapterError(
                    f"제주항공 달력을 {search_month}로 옮기지 못했다(표시={shown})"
                )
        return response_info.value

    @staticmethod
    def _request_search_start(response) -> date:
        """실제로 나간 POST 본문의 ``searchStartDate``를 읽는다."""
        try:
            form = parse_qs(response.request.post_data or "", strict_parsing=True)
            request = json.loads(form["lowestFareCalendar"][0])
            starts = {route["searchStartDate"] for route in request["tripRoute"]}
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise AdapterError("제주항공 달력 POST 본문에서 searchStartDate를 못 읽었다") from exc
        if len(starts) != 1:
            raise AdapterError(f"제주항공 달력 요청의 시작 월이 여러 개다: {sorted(starts)}")
        try:
            return date.fromisoformat(starts.pop())
        except ValueError as exc:
            raise AdapterError("제주항공 달력 searchStartDate 형식이 다르다") from exc

    @staticmethod
    def _calendar_response_state(response) -> str:
        """UI 응답을 data / empty(결과 없음) / invalid로만 분류한다."""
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

    def capture_directions(self, cap: RawCapture) -> list[tuple[str, str]]:
        """이 capture 1건은 왕복 두 방향을 함께 덮는다.

        POST 본문의 ``tripRoute``가 ``O->D``와 ``D->O`` 두 구간이고
        (:meth:`_validate_request_body`가 그것을 강제한다), 응답도 두 방향의
        달력을 함께 준다. 그러므로 ``data={}`` 같은 "조회 결과 없음"도 두 방향
        모두에 대한 관측이다. 러너가 요청 방향에만 ``is_operating=0``을 남기면,
        파는 날에는 양방향 snapshot이 있고 안 파는 날에는 한 방향만 남는다.
        """
        return [
            (cap.req_origin, cap.req_destination),
            (cap.req_destination, cap.req_origin),
        ]

    # ------------------------------------------------------------------
    # 순수 parse
    # ------------------------------------------------------------------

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
    def _capture_window(cap: RawCapture) -> tuple[date, date]:
        try:
            window_from = date.fromisoformat(cap.req_date_from)
            window_to = date.fromisoformat(cap.req_date_to)
        except (TypeError, ValueError) as exc:
            raise ParseError(
                f"제주항공 달력 요청 날짜 범위가 잘못됐다: "
                f"{cap.req_date_from}..{cap.req_date_to}"
            ) from exc
        if window_from > window_to:
            raise ParseError(
                f"제주항공 달력 요청 날짜 범위가 역전됐다: "
                f"{cap.req_date_from}..{cap.req_date_to}"
            )
        return window_from, window_to

    @classmethod
    def _validate_request_body(cls, cap: RawCapture) -> None:
        """실제 POST 본문과 capture의 요청 축이 어긋나지 않았는지 본다."""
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
            search_start = date.fromisoformat(search_dates[0])
        except (TypeError, ValueError) as exc:
            raise ParseError(f"제주항공 달력 실제 POST 시작일={search_dates[0]!r}") from exc
        if passengers != [{"type": "ADT", "count": "1"}]:
            raise ParseError(f"제주항공 달력 실제 POST 승객={passengers!r}")

        # capture의 날짜 창은 이 요청에서 나와야 한다. 상상한 창이 raw에 박히면
        # 재파싱으로도 못 고친다.
        window_from, window_to = cls._capture_window(cap)
        if (window_from, window_to) != _window_for(search_start):
            raise ParseError(
                f"제주항공 capture 창이 실제 요청과 다르다: "
                f"capture={window_from}..{window_to}, "
                f"searchStartDate={search_start} 기준={_window_for(search_start)}"
            )

    def parse(self, cap: RawCapture) -> list[PriceObs]:
        if cap.body is None:
            raise ParseError("본문 없는 capture는 파싱할 수 없다")
        text = cap.body.decode("utf-8", "ignore")
        if cap.http_status in (403, 429) or looks_like_challenge(text):
            raise BotChallengeError(
                f"{cap.request_url}: HTTP {cap.http_status} 차단/확인 화면; 중단"
            )
        if cap.http_status != 200:
            raise ParseError(f"{cap.request_url}: HTTP {cap.http_status}")
        if cap.endpoint != "calendar_rt":
            raise ParseError(f"알 수 없는 제주항공 endpoint={cap.endpoint!r}")
        self._validate_request_body(cap)
        window_from, window_to = self._capture_window(cap)

        try:
            payload = json.loads(cap.body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ParseError("제주항공 달력 응답이 JSON이 아니다") from exc
        if not isinstance(payload, dict) or payload.get("code") != "0000":
            code = payload.get("code") if isinstance(payload, dict) else None
            raise ParseError(f"제주항공 달력 최상위/응답 코드 오류: code={code!r}")
        if payload.get("data") == {}:
            # 사이트 자체 주석: "성공(code 0000)이어도 조회 결과가 없으면
            # data.data가 빈 객체({})로 내려온다". 명시적 결과 없음이다.
            raise NoServiceError(
                f"{cap.req_origin}->{cap.req_destination} "
                f"{cap.req_date_from}..{cap.req_date_to}: data={{}} (조회 결과 없음)"
            )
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
        seen: set[tuple[str, str, str]] = set()
        rows: list[PriceObs] = []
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

            raw_date = item.get("departureDate")
            if not isinstance(raw_date, str) or not (match := _DATE_TIME.fullmatch(raw_date)):
                raise ParseError(f"제주항공 달력 item[{index}] 날짜={raw_date!r}")
            try:
                travel_date = date.fromisoformat(match.group(1))
            except ValueError as exc:
                raise ParseError(
                    f"제주항공 달력 item[{index}] 잘못된 날짜={raw_date!r}"
                ) from exc
            compact_date = item.get("cvtDepartureDate")
            if not isinstance(compact_date, str) or not _COMPACT_DATE.fullmatch(compact_date):
                raise ParseError(
                    f"제주항공 달력 item[{index}] cvtDepartureDate={compact_date!r}"
                )
            if compact_date != travel_date.isoformat().replace("-", ""):
                raise ParseError(
                    f"제주항공 달력 날짜 불일치: {raw_date!r} != {compact_date!r}"
                )
            no_flights = item.get("noFlights")
            is_holiday = item.get("isHoliday")
            if not isinstance(no_flights, bool) or not isinstance(is_holiday, bool):
                raise ParseError(
                    f"제주항공 달력 item[{index}] noFlights/isHoliday가 bool이 아니다"
                )

            key = (origin, destination, travel_date.isoformat())
            if key in seen:
                raise ParseError(f"제주항공 달력 중복 날짜/방향={key}")
            seen.add(key)
            if travel_date > window_to:
                # 뒤로 넘치는 건 실측에서 본 적이 없다. 창 계산이 틀렸다는 뜻이다.
                raise ParseError(
                    f"제주항공 달력 item[{index}] 날짜 {travel_date}가 "
                    f"요청 창 {window_from}..{window_to} 뒤로 넘친다"
                )
            if travel_date < window_from:
                # 서버는 창 앞쪽에 며칠을 더 붙여 준다(실측: searchStartDate
                # 2027-01-01 응답에 2026-12-31이 하나 붙었다). 그 날짜는 앞
                # capture가 이미 덮었으므로 여기서는 버린다. 같은 자연키가 한
                # 실행에서 두 번 쌓이지 않게 하는 것이기도 하다.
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

            rows.append(
                PriceObs(
                    carrier=self.carrier,
                    origin=origin,
                    destination=destination,
                    travel_date=travel_date.isoformat(),
                    trip_type=expected[direction],
                    point_of_sale=cap.req_pos,
                    currency=currency,
                    price_kind="calendar",
                    amount=amount,
                    extras=extras,
                )
            )

        self._assert_directions_cover_window(cap, rows, expected, window_from, window_to)

        if all(row.extras["noFlights"] for row in rows):
            raise NoServiceError(
                f"{cap.req_origin}->{cap.req_destination} {cap.req_date_from}..{cap.req_date_to}: "
                "모든 달력 행 noFlights=true"
            )
        return rows

    @staticmethod
    def _assert_directions_cover_window(cap: RawCapture, rows: list[PriceObs],
                                        expected: dict, window_from: date,
                                        window_to: date) -> None:
        """양방향이 요청 창의 **끝까지 연속으로** 왔는지 본다.

        서버는 창의 앞쪽 며칠(오늘 이전)을 잘라내지만 뒤쪽은 자르지 않는다
        (실측 3건: 09-08..10-31 / 11-01..12-31 / 01-01..02-28). 그래서 시작은
        창 안이기만 하면 되고, 끝은 창의 마지막 날과 같아야 하며, 그 사이는
        빠진 날이 없어야 한다. 두 방향의 날짜 집합도 같아야 한다.
        """
        by_direction: dict[tuple[str, str], set[date]] = {}
        for row in rows:
            by_direction.setdefault((row.origin, row.destination), set()).add(
                date.fromisoformat(row.travel_date)
            )
        missing_direction = set(expected) - set(by_direction)
        if missing_direction:
            raise ParseError(
                f"제주항공 달력 방향 누락: expected={sorted(expected)}, "
                f"wire={sorted(by_direction)}"
            )
        reference: set[date] | None = None
        for direction in sorted(expected):
            dates = by_direction[direction]
            first, last = min(dates), max(dates)
            if last != window_to:
                raise ParseError(
                    f"제주항공 달력이 요청 창 끝까지 오지 않았다 {direction}: "
                    f"마지막={last}, 요청 창={window_from}..{window_to}"
                )
            span = {first + timedelta(days=i) for i in range((last - first).days + 1)}
            if dates != span:
                gaps = sorted(d.isoformat() for d in (span - dates))[:3]
                raise ParseError(
                    f"제주항공 달력 날짜가 연속이 아니다 {direction}: 빠진 날={gaps}"
                )
            if reference is None:
                reference = dates
            elif dates != reference:
                raise ParseError(
                    f"제주항공 달력 두 방향의 날짜 집합이 다르다 {direction}"
                )
