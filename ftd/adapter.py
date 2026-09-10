"""항공사 어댑터 경계.

항공사별 테이블을 만들지 않는다. 항공사 차이는 이 인터페이스 뒤로 흡수하고,
고유 필드(fare basis, 기종, 세금 코드별 내역 등)는 ``PriceObs.extras`` JSON이나
원본 재조회로 해결한다.

``parse``는 순수함수다. 네트워크 접근 금지. ``RawCapture.body``만 받아 행을
뱉는다. 그래서 저장된 실응답이 그대로 테스트 픽스처가 된다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

#: price_obs.trip_type 허용값. RT_OUT/RT_IN은 왕복 요청의 방향별
#: 구성가격이다.
TRIP_TYPES = ("OW", "RT_OUT", "RT_IN")
#: price_obs.price_kind 허용값.
#: calendar     달력/월별 최저가 표시. 실제 조회가와 다를 수 있다(실측: 78,000 vs 76,500).
#: availability 실제 조회 결과의 가격.
PRICE_KINDS = ("calendar", "availability")
#: 요청 단위의 여정 종류. price_obs의 trip_type과 다르다(요청은 RT 한 번, 행은 RT_OUT/RT_IN).
REQ_TRIP_TYPES = ("OW", "RT")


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


def utc_now() -> str:
    """UTC ISO8601. capture의 시각 축은 전부 이 형식이다."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def looks_like_challenge(text: str) -> bool:
    folded = text.casefold()
    return any(marker in folded for marker in CHALLENGE_MARKERS)


class AdapterError(RuntimeError):
    """어댑터 경계에서 나는 실패의 뿌리."""


class ParseError(AdapterError):
    """응답 구조가 예상과 다르다. fail-closed 대상."""


class NoServiceError(AdapterError):
    """항공사가 "이 노선/기간은 운항(판매)하지 않는다"고 **명시적으로** 응답했다.

    이건 정상적인 관측 결과다. 러너는 죽지 않고 ``route_snapshot``에
    ``is_operating=0``으로 남긴다.

    구조를 못 찾아서 0건이 나온 경우에 이 예외를 던지면 안 된다. 그건
    :class:`ParseError`다. 둘을 섞으면 응답 구조가 바뀌었을 때 전 노선이
    "운항 안 함"으로 조용히 기록된다 — fail-closed로 막으려던 바로 그 실패다.

    응답 본문을 보고 "미운항"이라고 판정할 근거가 없으면 이 예외를 쓰지 말고
    :class:`ParseError`를 던진다.
    """



class UnsupportedRequest(AdapterError):
    """아직 구현 범위가 아닌 POS/여정 종류다."""


class BotChallengeError(ParseError):
    """CAPTCHA/봇 차단을 만났다. 우회하거나 재시도하지 않고 중단한다."""


class ZeroAmountError(ParseError):
    """amount = 0. 파싱 실패로 간주한다. 미판매는 0이 아니라 None이다."""


class NonIntegerAmountError(ParseError):
    """amount가 정수가 아니다. 통화 최소 단위 정수만 저장한다."""


@dataclass(frozen=True)
class Route:
    """수집 대상 노선 1개(방향 포함)."""

    carrier: str
    origin: str
    destination: str


@dataclass(frozen=True)
class RawCapture:
    """HTTP 요청 1회의 원본. raw_capture 테이블 1행에 대응한다.

    ``body``는 디코드하지 않은 응답 바이트 그대로다. 저장할 때 gzip으로 압축한다.
    응답 자체를 못 받았으면 ``body``는 None이고 ``transport_error``가 찬다.
    """

    carrier: str
    endpoint: str
    captured_at: str                 # UTC ISO8601
    request_url: str
    req_origin: str
    req_destination: str
    req_trip_type: str               # REQ_TRIP_TYPES
    req_pos: str
    req_currency: str
    req_date_from: str
    req_date_to: str
    parser_version: str
    request_method: str = "GET"
    request_body: str | None = None
    http_status: int | None = None
    transport_error: str | None = None
    content_type: str | None = None
    body: bytes | None = None
    capture_id: str | None = None    # 저장 시점에 db가 채운다

    def __post_init__(self):
        if self.req_trip_type not in REQ_TRIP_TYPES:
            raise ValueError(f"req_trip_type={self.req_trip_type!r} (허용: {REQ_TRIP_TYPES})")
        if self.http_status is None and self.transport_error is None:
            raise ValueError("http_status와 transport_error가 둘 다 비었다")


@dataclass(frozen=True)
class PriceObs:
    """정규화된 가격 행 1개. price_obs 테이블 1행에 대응한다.

    자연키는 아래 8개다. 하나라도 빠지면 서로 다른 가격이 같은 행으로 뭉개진다::

        carrier, origin, destination, travel_date,
        trip_type, point_of_sale, currency, price_kind

    ``amount``: 통화의 최소 단위 **정수**다(KRW/JPY는 원/엔 그대로). 부동소수점을
    쓰지 않는 이유는 경로 합산에서 76500.00000001 같은 값이 생기면 최저가 비교와
    ``GROUP BY amount``가 조용히 어긋나기 때문이다. JSON에서 76500.0처럼 실수로
    들어오면 정수로 접고, 소수부가 있으면 :class:`NonIntegerAmountError`를 던진다.
    미판매/매진은 None. 0은 파싱 실패이므로 여기서 막는다.
    """

    carrier: str
    origin: str
    destination: str
    travel_date: str                 # 이 구간의 출발일 (응답에 실린 값)
    trip_type: str                   # TRIP_TYPES
    point_of_sale: str
    currency: str
    price_kind: str                  # PRICE_KINDS
    amount: int | None
    pair_date: str | None = None      # availability: 가격을 만든 상대편 출발일
    itinerary_key: str | None = None  # availability: 같은 실제 조회 세트
    extras: dict = field(default_factory=dict)

    NATURAL_KEY = (
        "carrier", "origin", "destination", "travel_date",
        "trip_type", "point_of_sale", "currency", "price_kind",
    )

    def __post_init__(self):
        if self.trip_type not in TRIP_TYPES:
            raise ValueError(f"trip_type={self.trip_type!r} (허용: {TRIP_TYPES})")
        if self.price_kind not in PRICE_KINDS:
            raise ValueError(f"price_kind={self.price_kind!r} (허용: {PRICE_KINDS})")
        if len(self.currency) != 3:
            raise ValueError(f"currency={self.currency!r} (3자리 통화코드)")
        if self.amount is not None:
            if isinstance(self.amount, bool) or not isinstance(self.amount, (int, float)):
                raise NonIntegerAmountError(f"amount={self.amount!r} (수가 아니다)")
            if self.amount != int(self.amount):
                raise NonIntegerAmountError(
                    f"{self.origin}->{self.destination} {self.travel_date}: "
                    f"amount={self.amount} (소수부가 있다. 통화 최소 단위 정수만 받는다)"
                )
            object.__setattr__(self, "amount", int(self.amount))
            if self.amount == 0:
                raise ZeroAmountError(
                    f"{self.origin}->{self.destination} {self.travel_date}: amount=0. "
                    "파싱 실패로 본다. 미판매라면 None이어야 한다."
                )
            if self.amount < 0:
                raise ParseError(f"amount={self.amount} (음수)")
        if self.trip_type == "OW":
            if self.pair_date is not None or self.itinerary_key is not None:
                raise ValueError("OW 행에 pair_date/itinerary_key를 넣지 않는다")
        elif self.price_kind == "availability" and self.pair_date is None:
            raise ValueError(
                f"{self.trip_type} availability 행에는 pair_date"
                "(상대편 출발일)가 필요하다"
            )

    def key(self) -> tuple:
        return tuple(getattr(self, k) for k in self.NATURAL_KEY)

    def extras_json(self) -> str | None:
        return json.dumps(self.extras, ensure_ascii=False, sort_keys=True) if self.extras else None


@runtime_checkable
class CarrierAdapter(Protocol):
    """항공사 1개를 수집하는 방법.

    ``routes``는 항공사의 현재 노선을 확인하기 위해 네트워크를 쓸 수
    있고 ``fetch``는 가격 응답을 받는다. ``parse``만은 반드시 순수함수다.
    """

    carrier: str
    #: parse 로직의 버전. 바꿀 때마다 올린다. 재파싱 결과를 구분하는 축이다.
    parser_version: str
    #: 요청한 노선 방향에 해당하는 raw_capture.endpoint. 한 노선에서 역방향
    #: capture도 만드는 어댑터가 있으므로, 최근 수집 기록에서 노선을 되살릴 때
    #: 이 값으로 거른다(:func:`ftd.runner.discover_routes`).
    primary_endpoint: str

    def routes(self) -> list[Route]:
        """수집 대상 노선. 추측한 노선표가 아니라 확인된 것만."""
        ...

    def fetch(self, o: str, d: str, trip_type: str, pos: str) -> list[RawCapture]:
        """네트워크 호출. 응답을 해석하지 않고 원본 그대로 담아 돌려준다."""
        ...

    def parse(self, cap: RawCapture) -> list[PriceObs]:
        """순수함수. cap.body만 보고 행을 만든다.

        빈 리스트를 돌려주면 안 된다. 행이 0건일 때는 응답 본문을 보고 갈라야 한다.

        * 항공사가 미운항/미판매를 명시했다 -> :class:`NoServiceError`
        * 그 외 전부(구조를 못 찾음 포함)   -> :class:`ParseError`

        판정할 근거가 없으면 :class:`ParseError`다. 헷갈리면 ParseError로 던져라.
        """
        ...

    # 선택 메서드(``airport_rows``와 같이 Protocol 필수 항목은 아니다).
    #
    # ``capture_directions(cap) -> list[tuple[str, str]]``
    #     이 capture 1건이 실제로 덮는 구간 방향. 러너는 :class:`NoServiceError`
    #     때 이 방향들에 ``route_snapshot(is_operating=0)``을 남긴다. 구현하지
    #     않으면 요청 방향 ``(req_origin, req_destination)`` 하나로 본다.
    #
    #     한 응답에 왕복 두 방향이 함께 오는 항공사(제주항공, 트리니티)는 반드시
    #     구현한다. 성공했을 때는 파싱된 행의 실제 방향으로 양방향 snapshot이
    #     남는데, 미운항일 때만 요청 방향 하나만 남으면 같은 노선의 관측 축이
    #     날마다 달라진다.


# ---------------------------------------------------------------------------
# 어댑터 공용 경계 검사
#
# 세 어댑터의 fetch/parse 앞머리가 라벨만 빼고 같았다. 특히 parse 앞머리는
# fail-closed 규칙(차단 화면, 비200, 모르는 endpoint) 그 자체라서 세 벌로 두면
# 한 곳만 고쳐졌을 때 조용히 갈라진다.
# ---------------------------------------------------------------------------


def require_supported(adapter, o: str, d: str, trip_type: str, pos: str, *,
                      label: str, trip_types: tuple = ("RT",),
                      pos_values: tuple = ("KOR",)) -> None:
    """수집 범위 밖의 요청을 네트워크 전에 막는다.

    노선 확인은 ``adapter.routes()``로 한다 — 추측한 노선표가 아니라 항공사가
    실제로 활성으로 준 것만 요청한다.
    """
    if trip_type not in trip_types:
        raise UnsupportedRequest(
            f"현재 {label} 어댑터는 한국발 일본 {'/'.join(trip_types)}만 지원한다"
        )
    if pos not in pos_values:
        raise UnsupportedRequest(
            f"현재 {label} 어댑터의 POS는 {'/'.join(pos_values)}만 지원한다"
        )
    if Route(adapter.carrier, o, d) not in set(adapter.routes()):
        raise UnsupportedRequest(
            f"{label}에서 확인되지 않은 한국발 일본 노선: {o}->{d}"
        )


def assert_parsable(cap: RawCapture, endpoints: set[str], *, label: str) -> str:
    """parse가 본문을 읽기 전에 통과해야 하는 공통 검사. 디코드한 본문을 돌려준다.

    * 본문 없음 / 비200 / 모르는 endpoint -> :class:`ParseError`
    * 403·429이거나 확인 화면 문구        -> :class:`BotChallengeError` (재시도 없음)
    """
    if cap.body is None:
        raise ParseError("본문 없는 capture는 파싱할 수 없다")
    text = cap.body.decode("utf-8", "ignore")
    if cap.http_status in (403, 429) or looks_like_challenge(text):
        raise BotChallengeError(
            f"{cap.request_url}: HTTP {cap.http_status} 차단/확인 화면; 중단"
        )
    if cap.http_status != 200:
        raise ParseError(f"{cap.request_url}: HTTP {cap.http_status}")
    if cap.endpoint not in endpoints:
        raise ParseError(f"알 수 없는 {label} endpoint={cap.endpoint!r}")
    return text


def capture_fields(adapter, *, endpoint: str, request_url: str, o: str, d: str,
                   date_from, date_to, trip_type: str = "RT", pos: str = "KOR",
                   currency: str = "KRW", request_method: str = "GET",
                   request_body: str | None = None) -> dict:
    """:class:`RawCapture`의 공통 필드. 요청 축이 어댑터마다 흩어지지 않게 한곳에서 만든다.

    ``req_*``는 price_obs 자연키의 근거이기도 하다. 세 어댑터가 각자 조립하면
    한 곳에서 축이 빠져도 눈에 띄지 않는다.
    """
    return dict(
        carrier=adapter.carrier,
        endpoint=endpoint,
        captured_at=utc_now(),
        request_url=request_url,
        request_method=request_method,
        request_body=request_body,
        req_origin=o,
        req_destination=d,
        req_trip_type=trip_type,
        req_pos=pos,
        req_currency=currency,
        req_date_from=date_from.isoformat() if hasattr(date_from, "isoformat") else date_from,
        req_date_to=date_to.isoformat() if hasattr(date_to, "isoformat") else date_to,
        parser_version=adapter.parser_version,
    )
