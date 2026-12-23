"""항공사 어댑터가 공유하는 실제 Chrome 세션.

세 어댑터가 각자 복사해 갖고 있던 Chrome 기동/CDP 연결/봇 차단 감지를 한곳에
모은다. 항공사별로 다른 것은 어떤 URL을 열고 어떤 DOM을 누르느냐이지 브라우저를
띄우는 방법이 아니다.

두 가지 규칙을 여기서 강제한다.

1. **화면 표시 Chrome만 쓴다.** headless 옵션은 없다. Playwright가 띄운
   headless Chromium은 진에어의 Cloudflare Managed Challenge에 걸렸고, 같은
   머신의 일반 Chrome은 통과했다. 지문을 숨기지 않고 Chrome의 정상 시작 경로만
   사용한다. ``bin/collect-all``은 이 Chrome을 모니터 대신 전용 가상 화면
   (``kwin_wayland --virtual``)에 띄운다. 창을 가진 일반 Chrome인 건 같다.
2. **가격 요청은 브라우저가 보낸다.** :func:`request_in_page`는 페이지 컨텍스트
   안에서 ``fetch``를 실행하고 브라우저가 실제로 받은 응답 바이트를 돌려준다.
   Playwright의 ``context.request``는 드라이버(Node) 프로세스가 보내는 별개의
   HTTP다. 쿠키만 같고 TLS/헤더 지문은 Chrome이 아니므로, 정상 Chrome을 띄운
   의미가 정작 중요한 요청에서 사라진다. 이 모듈은 그 경로를 제공하지 않는다.
"""

from __future__ import annotations

import logging
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Response,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from ftd.adapter import (
    AdapterError,
    BotChallengeError,
    BrowserGoneError,
    CHALLENGE_MARKERS,
    DEFAULT_ROUTES_FILE,
    Route,
    UnsupportedRequest,
    load_route_policy,
    looks_like_challenge,
    utc_now,
)

log = logging.getLogger("ftd.browser")

# 봇 차단 판정과 이 두 예외는 어댑터 경계(:mod:`ftd.adapter`)에 있다. parse가
# 순수함수라서 브라우저 없이도 같은 판정을 해야 하기 때문이다. 어댑터들이
# 이 모듈에서 가져다 쓰고 있으므로 이름은 여기에 그대로 남겨 둔다.
__all__ = [
    "AdapterError",
    "BotChallengeError",
    "BrowserGoneError",
    "CHALLENGE_MARKERS",
    "ChromeAdapter",
    "ChromeSession",
    "Overlay",
    "UnsupportedRequest",
    "describe_click_blocker",
    "dismiss_overlays",
    "looks_like_challenge",
    "request_in_page",
    "utc_now",
]


class ChromeSession:
    """전용 프로필로 일반 Chrome을 띄우고 CDP로 붙는다.

    Playwright의 ``launch_persistent_context``가 아니라 Chrome 프로세스를 그대로
    시작한 뒤 DevTools로 연결한다. 프로필이 남으므로 쿠키/로컬 저장소는 다음
    실행에도 이어진다.
    """

    def __init__(self, *, profile_dir: Path | str, start_url: str,
                 channel: str = "chrome", timeout_ms: int = 30_000):
        self.profile_dir = Path(profile_dir)
        self.start_url = start_url
        self.channel = channel
        self.timeout_ms = timeout_ms
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._process: subprocess.Popen | None = None
        self._crashed = False
        # Chrome 자체 stderr. 시작 실패 원인을 남기려고 버리지 않는다.
        self.chrome_log = self.profile_dir.parent / "logs" / f"chrome-{self.profile_dir.name}.log"
        self._chrome_log_file = None

    # ------------------------------------------------------------------
    # 수명주기
    # ------------------------------------------------------------------

    @property
    def page(self) -> Page | None:
        return self._page

    @property
    def context(self) -> BrowserContext | None:
        return self._context

    def is_open(self) -> bool:
        return self._page is not None and not self._page.is_closed()

    def gone_reason(self) -> str | None:
        """시작한 세션을 더 쓸 수 없으면 그 이유, 멀쩡하거나 시작 전이면 None.

        죽은 드라이버에 묻다가 멈추지 않도록 원격 호출 없이 로컬 상태만 본다.
        드라이버 연결이 끊긴 사실은 Playwright 공개 API에 없어서 내부 연결의
        ``_closed_error``를 읽는다(없으면 그 검사만 건너뛴다).
        """
        if self._process is None:
            return None
        if self._process.poll() is not None:
            return f"Chrome 프로세스가 종료됐다(rc={self._process.returncode})"
        impl = getattr(self._playwright, "_impl_obj", None)
        connection = getattr(impl, "_connection", None)
        if getattr(connection, "_closed_error", None) is not None:
            return "Playwright 드라이버 연결이 끊겼다"
        if self._browser is not None and not self._browser.is_connected():
            return "Chrome DevTools 연결이 끊겼다"
        if self._crashed:
            return "페이지가 크래시했다"
        if self._page is None or self._page.is_closed():
            return "페이지가 닫혔다"
        return None

    def _mark_crashed(self, _page=None) -> None:
        self._crashed = True
        log.error("Chrome 페이지가 크래시했다")

    def start(self) -> Page:
        """Chrome을 띄우고 ``start_url``이 열린 페이지를 돌려준다."""
        if self.is_open():
            return self._page
        if self._process is not None:
            # 한 번 시작한 세션은 다시 띄우지 않는다. 죽은 드라이버 위에서
            # sync_playwright()를 또 시작하면 예외 없이 멈출 수 있다.
            raise BrowserGoneError(
                f"이미 시작한 Chrome 세션을 잃었다: {self.gone_reason() or '페이지가 닫혔다'}"
            )

        self._playwright = sync_playwright().start()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        port = self._free_debug_port()
        self.chrome_log.parent.mkdir(parents=True, exist_ok=True)
        self._chrome_log_file = self.chrome_log.open("a", encoding="utf-8")
        self._chrome_log_file.write(f"\n=== {utc_now()} Chrome 시작 {self.start_url}\n")
        self._chrome_log_file.flush()
        self._chrome_log_start = self._chrome_log_file.tell()
        self._process = subprocess.Popen(
            [
                self._chrome_executable(),
                f"--remote-debugging-port={port}",
                "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={self.profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--lang=ko-KR",
                self.start_url,
            ],
            stdout=self._chrome_log_file,
            stderr=subprocess.STDOUT,
        )
        self._connect(f"http://127.0.0.1:{port}")
        self._page.set_default_timeout(self.timeout_ms)
        return self._page

    def _connect(self, endpoint: str) -> None:
        chromium = self._playwright.chromium
        deadline = time.monotonic() + self.timeout_ms / 1000
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                raise AdapterError(
                    f"일반 Chrome이 시작 중 종료됐다(rc={self._process.returncode}). "
                    f"같은 프로필({self.profile_dir})로 이미 떠 있는 Chrome이 있으면 "
                    "새 프로세스는 URL만 넘기고 바로 끝난다. 그 창을 먼저 닫아라."
                    f"{self._chrome_log_tail()}"
                )
            try:
                self._browser = chromium.connect_over_cdp(endpoint, timeout=1_000)
                break
            except (PlaywrightError, PlaywrightTimeoutError) as exc:
                last_error = exc
                time.sleep(0.1)
        else:
            raise AdapterError(
                f"일반 Chrome DevTools 연결 실패: {last_error}{self._chrome_log_tail()}"
            )

        if not self._browser.contexts:
            raise AdapterError("일반 Chrome에 기본 browser context가 없다")
        self._context = self._browser.contexts[0]
        self._page = (
            self._context.pages[0] if self._context.pages else self._context.new_page()
        )
        self._page.on("crash", self._mark_crashed)

    def _chrome_log_tail(self, lines: int = 15) -> str:
        """이번 시작 이후 Chrome이 남긴 출력의 끝부분(오류 메시지에 붙인다)."""
        if self._chrome_log_file is None:
            return ""
        try:
            self._chrome_log_file.flush()
            with self.chrome_log.open(encoding="utf-8", errors="replace") as f:
                f.seek(self._chrome_log_start)
                tail = f.read().splitlines()[-lines:]
        except OSError:
            return ""
        body = "\n".join(tail) if tail else "(출력 없음)"
        return f"\nChrome 출력({self.chrome_log}) 끝부분:\n{body}"

    def close(self) -> None:
        try:
            # CDP로 붙은 기본 context는 따로 닫지 않는다. browser.close()가 외부
            # Chrome까지 정상 종료한다.
            if self._browser is not None:
                self._browser.close()
        except PlaywrightError:
            pass
        finally:
            if self._process is not None and self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait(timeout=5)
            if self._playwright is not None:
                self._playwright.stop()
        self._page = None
        self._context = None
        self._browser = None
        self._process = None
        if self._chrome_log_file is not None:
            self._chrome_log_file.close()
            self._chrome_log_file = None
        self._playwright = None

    # ------------------------------------------------------------------
    # 환경
    # ------------------------------------------------------------------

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

    # ------------------------------------------------------------------
    # 봇 차단
    # ------------------------------------------------------------------

    def assert_no_challenge(self, carrier_label: str, *,
                            passive_recaptcha: bool = False) -> None:
        """확인 화면이면 중단한다.

        ``passive_recaptcha``는 정상 화면에도 reCAPTCHA v3 배지를 늘 붙여 두는
        사이트용이다. 배지는 넘기고, 사람에게 문제를 내는 창(``bframe``)이 보일
        때만 확인 화면으로 본다.
        """
        page = self._page
        if page is None:
            return
        if passive_recaptcha:
            markers = page.locator("iframe[src*='/bframe' i]")
            marker_count = sum(
                markers.nth(i).is_visible() for i in range(markers.count())
            )
        else:
            marker_count = page.locator(
                "iframe[src*='captcha' i], [id*='captcha' i], [class*='captcha' i]"
            ).count()
        if marker_count or looks_like_challenge(page.title()):
            raise BotChallengeError(
                f"{carrier_label} CAPTCHA/확인 화면 감지; 재시도하지 않고 중단"
            )

    def raise_page_failure(self, carrier_label: str, exc: Exception) -> None:
        page = self._page
        try:
            title = page.title() if page is not None else ""
            content = page.content()[:200_000] if page is not None else ""
        except PlaywrightError:
            title, content = "", ""
        if looks_like_challenge(f"{title}\n{content}"):
            raise BotChallengeError(
                f"{carrier_label} CAPTCHA/확인 화면 감지; 재시도하지 않고 중단"
            ) from exc
        raise AdapterError(f"{carrier_label} 예약 페이지 초기화 실패: {exc}") from exc


def request_in_page(page: Page, url: str, *, timeout_ms: int = 30_000) -> Response:
    """페이지 컨텍스트에서 ``fetch``를 돌리고 브라우저가 받은 응답을 돌려준다.

    요청을 보내는 주체가 실제 Chrome이므로 쿠키뿐 아니라 UA/TLS/헤더 순서까지
    화면에서 나가는 요청과 같다. 응답 본문은 ``Response.body()``로 브라우저가
    받은 바이트 그대로 읽는다.

    JS 쪽 ``fetch``가 CORS로 본문을 못 읽어도 상관없다. 우리가 보는 것은 JS의
    반환값이 아니라 네트워크 계층의 응답이다.
    """
    with page.expect_response(lambda r: r.url == url, timeout=timeout_ms) as info:
        page.evaluate(
            "u => { fetch(u, {credentials: 'include'}).catch(() => {}); }", url
        )
    return info.value


# ---------------------------------------------------------------------------
# 오버레이(공지 티커/프로모션 팝업/이벤트 창)
#
# 세 사이트 모두 body 직속 ``position: fixed`` 요소를 띄운다. 그 요소가 누르려는
# 버튼과 겹치면 Playwright는 클릭을 재시도하다 타임아웃으로 죽는다. 실측:
#
#   진에어  #topNotice          z-index 105, 화면 맨 위 40px, onclick=hideTopNotice()
#   진에어  공항 선택 레이어     z-index 100, 화면 전체
#   제주항공 #btn-close-nday     지연되어 뜨는 프로모션 팝업의 닫기 버튼
#
# 닫는 방법은 사이트 자신이 HTML에 적어 둔다(닫기 버튼과 그 onclick). 그래서
# 요소를 지우거나 스타일을 덮어쓰지 않고, 사이트의 닫기 컨트롤을 그대로 누른다.
# 그렇게 해야 사이트가 "닫았다"를 쿠키/로컬 저장소에 남기고 다음 실행에서 덜 뜬다.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Overlay:
    """클릭을 가로챌 수 있는 오버레이 1개와 그 닫는 법.

    ``close_selector``는 사이트 자신의 닫기 컨트롤이다. 그것이 화면에 보이면
    오버레이가 떠 있는 것으로 본다 — 컨테이너 선택자를 따로 알 필요가 없다.
    ``appear_timeout_ms``는 지연되어 뜨는 팝업을 이만큼 기다려 본다는 뜻이고,
    0이면 지금 보이는 것만 확인한다.
    """

    close_selector: str
    label: str
    appear_timeout_ms: int = 0


def dismiss_overlays(page: Page, overlays, *, carrier_label: str,
                     timeout_ms: int = 5_000) -> list[str]:
    """떠 있는 오버레이를 사이트 자체 닫기 컨트롤로 닫는다. 닫은 것의 이름을 돌려준다.

    닫기에 실패해도 예외를 올리지 않는다. 오버레이는 화면 일부만 가리므로 클릭이
    그대로 되는 경우가 많고, 여기서 죽이면 오히려 그날 수집이 통째로 사라진다.
    대신 경고를 남겨 구조 변화를 눈에 보이게 한다.
    """
    closed: list[str] = []
    for overlay in overlays:
        control = page.locator(overlay.close_selector)
        try:
            if overlay.appear_timeout_ms:
                try:
                    control.first.wait_for(
                        state="visible", timeout=overlay.appear_timeout_ms
                    )
                except PlaywrightTimeoutError:
                    continue
            elif not control.count() or not control.first.is_visible():
                continue
            control.first.click(timeout=timeout_ms)
            control.first.wait_for(state="hidden", timeout=timeout_ms)
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            log.warning("%s %s를 닫지 못했다(%s): %s",
                        carrier_label, overlay.label, overlay.close_selector, exc)
            continue
        closed.append(overlay.label)
        log.info("%s %s를 닫았다", carrier_label, overlay.label)
    return closed


def describe_click_blocker(page: Page, locator) -> str | None:
    """``locator`` 중심점을 실제로 덮고 있는 요소를 알려준다. 없으면 None.

    클릭이 타임아웃 났을 때 "무엇이 가로챘는가"를 추측하지 않기 위한 진단이다.
    Playwright의 call log도 같은 사실을 알려주지만, 그건 이미 30초를 버린 뒤다.
    """
    try:
        return locator.evaluate(
            r"""el => {
                 const r = el.getBoundingClientRect();
                 const top = document.elementFromPoint(r.x + r.width / 2,
                                                      r.y + r.height / 2);
                 if (!top || top === el || el.contains(top) || top.contains(el)) return null;
                 const cs = getComputedStyle(top);
                 const id = top.id ? '#' + top.id : '';
                 const cls = (top.className || '').toString().trim().split(/\s+/)[0];
                 return `${top.tagName.toLowerCase()}${id}${cls ? '.' + cls : ''} `
                      + `(position: ${cs.position}, z-index: ${cs.zIndex})`;
               }"""
        )
    except (PlaywrightError, PlaywrightTimeoutError):
        return None


# ---------------------------------------------------------------------------
# 어댑터 공통 부분
# ---------------------------------------------------------------------------


class ChromeAdapter:
    """실제 Chrome으로 화면을 조작하는 어댑터들의 공통 부분.

    세 어댑터가 각자 갖고 있던 것 중 사이트 특수성이 없는 것만 여기 모은다:
    세션 수명주기, 파서 전용 인스턴스 가드, 준비 대기와 봇 차단 확인, 오버레이
    닫기, 중앙 노선/공항 캐시. 어떤 화면을 어떻게 누르고 응답을 어떻게 읽는지는
    그대로 어댑터에 남는다.

    하위 클래스가 정하는 것::

        label            사람이 읽는 항공사 이름(로그/예외 메시지)
        booking_url      Chrome이 시작 인자로 여는 URL
        default_profile  지속 프로필 경로
        overlays         닫아야 할 오버레이들
        _ready_locator   페이지가 준비됐다고 볼 수 있는 요소
    """

    label: str = ""
    booking_url: str = ""
    default_profile: Path | None = None
    overlays: tuple = ()
    #: 정상 화면에도 reCAPTCHA v3 배지가 늘 있는 사이트면 True
    passive_recaptcha: bool = False

    def __init__(self, *, profile_dir: Path | str | None, channel: str = "chrome",
                 timeout_ms: int = 30_000):
        self.profile_dir = None if profile_dir is None else Path(profile_dir)
        self.channel = channel
        self.timeout_ms = timeout_ms
        self._session: ChromeSession | None = None
        self._routes: list | None = None
        self._offered: list[Route] | None = None
        self._airport_rows: dict[str, dict] = {}
        self.routes_file = DEFAULT_ROUTES_FILE

    def __enter__(self):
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
        """Chrome 세션을 닫는다. 여러 노선은 닫기 전 한 세션에서 수집한다."""
        if self._session is not None:
            self._session.close()
            self._session = None

    def _ready_locator(self, page: Page):
        """페이지가 쓸 준비가 됐음을 보이는 요소. 하위 클래스가 구현한다."""
        raise NotImplementedError

    def _ensure_page(self) -> Page:
        if self._session is not None and self._session.is_open():
            return self._session.page

        if self.profile_dir is None:
            raise AdapterError(
                f"{type(self).__name__}(profile_dir=None)은 파서 전용이다. 수집하려면 "
                "실제 Chrome 프로필 경로가 필요하다."
            )
        self._session = ChromeSession(
            profile_dir=self.profile_dir,
            start_url=self.booking_url,
            channel=self.channel,
            timeout_ms=self.timeout_ms,
        )
        page = self._session.start()
        try:
            # Chrome이 프로세스 시작 인자로 booking_url을 이미 탐색했다. 연결한 뒤
            # 같은 URL을 Playwright로 다시 goto하면 Cloudflare가 그 두 번째 탐색을
            # 자동화 요청으로 판정하므로 최초 탐색을 그대로 쓴다.
            self._ready_locator(page).wait_for(state="visible", timeout=self.timeout_ms)
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            self._session.raise_page_failure(self.label, exc)
        self._session.assert_no_challenge(
            self.label, passive_recaptcha=self.passive_recaptcha
        )
        self._dismiss_overlays(page)
        return page

    def _dismiss_overlays(self, page: Page) -> list[str]:
        return dismiss_overlays(page, self.overlays, carrier_label=self.label,
                                timeout_ms=min(self.timeout_ms, 5_000))

    def browser_gone(self) -> str | None:
        """러너가 노선마다 묻는 세션 상태. 쓸 수 없게 됐으면 이유를 돌려준다."""
        return None if self._session is None else self._session.gone_reason()

    def offered_routes(self) -> list[Route]:
        """항공사 예약 화면/API가 지금 파는 한국→일본 왕복 노선 전체.

        실행마다 한 번 읽고 캐시한다. 같은 응답에서 그 노선들의 공항 메타데이터도
        채운다. 하나도 못 찾으면 화면 구조가 바뀐 것으로 보고 중단한다.
        """
        if self._offered is None:
            self._airport_rows = {}
            offered = self._discover_offered_routes()
            if not offered:
                raise AdapterError(f"{self.label} 예약 화면에서 한국→일본 노선을 찾지 못했다")
            if len(set(offered)) != len(offered):
                raise AdapterError(f"{self.label} 노선 조사 결과에 중복이 있다")
            for route in offered:
                if route.carrier != self.carrier:
                    raise AdapterError(f"{self.label} 노선 조사 결과의 항공사가 다르다: {route}")
                for code in (route.origin, route.destination):
                    if code not in self._airport_rows:
                        raise AdapterError(
                            f"{self.label} 노선 {route.origin}->{route.destination}의 "
                            f"공항 {code} 정보가 응답에 없다"
                        )
            self._offered = sorted(offered, key=lambda r: (r.origin, r.destination))
        return list(self._offered)

    def routes(self) -> list[Route]:
        """이번 실행의 수집 대상: 항공사가 제시한 노선에서 제외 정책을 뺀 것."""
        if self._routes is None:
            policy = load_route_policy(self.carrier, self.routes_file)
            self._routes = policy.apply(self.offered_routes())
        return list(self._routes)

    def _discover_offered_routes(self) -> list[Route]:
        """하위 클래스가 항공사 응답에서 노선과 공항 메타데이터(_airport_rows)를 읽는다."""
        raise NotImplementedError

    def airport_rows(self) -> list[dict]:
        """조사한 노선의 공항을 항공사 응답에 있던 값 그대로 돌려준다."""
        self.offered_routes()
        return [self._airport_rows[key] for key in sorted(self._airport_rows)]
