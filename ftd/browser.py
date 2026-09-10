"""항공사 어댑터가 공유하는 실제 Chrome 세션.

세 어댑터가 각자 복사해 갖고 있던 Chrome 기동/CDP 연결/봇 차단 감지를 한곳에
모은다. 항공사별로 다른 것은 어떤 URL을 열고 어떤 DOM을 누르느냐이지 브라우저를
띄우는 방법이 아니다.

두 가지 규칙을 여기서 강제한다.

1. **화면 표시 Chrome만 쓴다.** headless 옵션은 없다. Playwright가 띄운
   headless Chromium은 진에어의 Cloudflare Managed Challenge에 걸렸고, 같은
   머신의 일반 Chrome은 통과했다. 지문을 숨기지 않고 Chrome의 정상 시작 경로만
   사용한다.
2. **가격 요청은 브라우저가 보낸다.** :func:`request_in_page`는 페이지 컨텍스트
   안에서 ``fetch``를 실행하고 브라우저가 실제로 받은 응답 바이트를 돌려준다.
   Playwright의 ``context.request``는 드라이버(Node) 프로세스가 보내는 별개의
   HTTP다. 쿠키만 같고 TLS/헤더 지문은 Chrome이 아니므로, 정상 Chrome을 띄운
   의미가 정작 중요한 요청에서 사라진다. 이 모듈은 그 경로를 제공하지 않는다.
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import time
from datetime import UTC, datetime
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

from ftd.adapter import AdapterError, ParseError

#: 봇 차단/확인 화면에서 공통으로 보이는 문구.
CHALLENGE_MARKERS = (
    "access denied",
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


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def looks_like_challenge(text: str) -> bool:
    folded = text.casefold()
    return any(marker in folded for marker in CHALLENGE_MARKERS)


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

    def start(self) -> Page:
        """Chrome을 띄우고 ``start_url``이 열린 페이지를 돌려준다."""
        if self.is_open():
            return self._page

        self._playwright = sync_playwright().start()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        port = self._free_debug_port()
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
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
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
        self._page = (
            self._context.pages[0] if self._context.pages else self._context.new_page()
        )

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

    def assert_no_challenge(self, carrier_label: str) -> None:
        page = self._page
        if page is None:
            return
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
