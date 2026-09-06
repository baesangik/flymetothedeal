"""수집기. fli를 직접 호출하는 유일한 모듈.

방침 (확정)
-----------
* horizon 60일 고정 — fli의 ``MAX_DAYS_PER_SEARCH=61`` 청킹을 피한다.
  청킹이 걸리면 요청이 병렬로 쪼개져서 capture와 raw 응답이 1:1로 안 맞는다.
* currency / pos 명시적 고정. fli 기본값(=Google 추론)을 쓰지 않는다.
* ``dep_date``는 **응답에 실린 값**만 쓴다. 요청한 검색 시작일은
  ``capture.req_from_date``에 따로 기록한다.
* 매 capture마다 ``req_origin == wire_origin`` 검증. 다르면 raise
  (fli의 Airport alias 치환 회귀 탐지 — fli_patch.py 참조).
* 0행 + 파싱성공 -> ``status='EMPTY'``. raise 하지 않는다.
  파싱 실패 / 전 행 드롭 / req!=wire -> raise.
* ``price=None``은 버리지 않고 NULL로 저장한다. ``n_priced``로 센다.

가격 파싱을 fli의 ``SearchDates.search()``에 맡기지 않는 이유
---------------------------------------------------------------
``SearchDates._search_chunk``는 ``if self.__parse_price(item)``으로
**가격 없는 날짜를 버린다.** 우리는 그 날짜도 NULL로 남겨야 하므로
원본 응답을 직접 디코드한다. 아이템 구조는 실측으로 확인했다::

    편도: ["2026-09-20", null,         [[null, 112400], "<token>"], 1]
    왕복: ["2026-09-20", "2026-09-27", [[null, 698900], "<token>"], 1]

와이어 프레이밍과 통화 토큰 해석은 fli의 헬퍼를 그대로 쓴다.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from ftd import db, fli_patch
from ftd.pairs import PAIRS, iata_codes

# fli_patch import 시점에 enum 교정 + 자기검증이 끝난다. 실패하면 여기 못 온다.
from fli.core import extract_currency_from_price_token
from fli.models import (
    Airport,
    DateSearchFilters,
    FlightSegment,
    MaxStops,
    PassengerInfo,
    SeatType,
    TripType,
)
from fli.search import _decoders as _dec
from fli.search._urls import with_locale_params
from fli.search._wire import parse_first_wrb_payload
from fli.search.dates import SearchDates

log = logging.getLogger("ftd.collect")

# ---- 고정 파라미터. 기본값 사용 금지. --------------------------------------
HORIZON_DAYS = 60
CURRENCY = "KRW"
POS_COUNTRY = "KR"
POS_LANGUAGE = "en"
TRIP_TYPE = "ONE_WAY"
ENDPOINT = "GetCalendarGraph"

#: 요청 간격(초). fli 내부 리미터는 10 req/s를 허용하지만 그 속도로
#: 지속 호출하면 Google이 429로 막는다(실측). 보수적으로 벌린다.
REQUEST_SPACING_S = 5.0
#: 연속 429가 이만큼 쌓이면 그날 수집을 중단한다. 계속 때리지 않는다.
MAX_CONSECUTIVE_429 = 3


class CollectError(RuntimeError):
    """수집기 자체의 실패. fail-closed 대상.

    ``res``에 부분 CaptureResult를 실어 보낸다. 실패해도 capture에
    wire_origin/http_status/raw_path를 남겨야 원인 추적이 가능하다.
    """

    def __init__(self, message: str, res: "CaptureResult | None" = None):
        super().__init__(message)
        self.res = res


class WireMismatchError(CollectError):
    """요청한 공항 코드와 와이어에 실린 코드가 다르다 (alias 치환)."""


class ParseFailure(CollectError):
    """HTTP는 성공했는데 응답을 해석하지 못했다."""


class RateLimited(CollectError):
    """Google이 429로 막았다."""


class TransportError(CollectError):
    """네트워크/전송 실패. HTTP 응답 자체를 못 받았다."""


class HttpError(CollectError):
    """200도 429도 아닌 HTTP 상태."""


@dataclass
class CaptureResult:
    origin: str
    dest: str
    status: str
    rows: list[dict] = field(default_factory=list)
    n_rows: int = 0
    n_priced: int = 0
    n_dropped_airport: int = 0
    http_status: int | None = None
    raw_path: str | None = None
    raw_bytes: int | None = None
    wire_origin: str | None = None
    wire_dest: str | None = None
    error: str | None = None


# ---------------------------------------------------------------------------
# fli 어댑터
# ---------------------------------------------------------------------------


class _DroppedAirportCounter:
    """``_parse_airport``의 미등록 코드 드롭을 센다.

    GetCalendarGraph 응답에는 leg/공항이 없으므로 이 카운터는 보통 0이다.
    그래도 배선해 둔다 — fli_patch가 회귀하거나 shopping 엔드포인트를
    추가하면 여기가 먼저 울린다.
    """

    def __init__(self):
        self.dropped = 0
        self._orig = None

    def __enter__(self):
        self._orig = _dec._parse_airport
        counter = self

        def wrapped(code: str):
            try:
                return counter._orig(code)
            except AttributeError:
                counter.dropped += 1
                raise

        _dec._parse_airport = wrapped
        return self

    def __exit__(self, *exc):
        _dec._parse_airport = self._orig
        return False


def _build_filters(origin: str, dest: str, from_date: str, to_date: str) -> DateSearchFilters:
    return DateSearchFilters(
        trip_type=TripType.ONE_WAY,
        passenger_info=PassengerInfo(adults=1),
        flight_segments=[
            FlightSegment(
                departure_airport=[[Airport[origin], 0]],
                arrival_airport=[[Airport[dest], 0]],
                travel_date=from_date,
            )
        ],
        stops=MaxStops.ANY,
        seat_type=SeatType.ECONOMY,
        from_date=from_date,
        to_date=to_date,
    )


def wire_codes(filters: DateSearchFilters) -> tuple[str, str]:
    """f.req에 실제로 실릴 출발/도착 코드를 뽑는다.

    구조: ``format()[1][13]`` = 세그먼트 목록,
    세그먼트[0] = 출발 ``[[[CODE, 0]]]``, [1] = 도착.
    모양이 다르면 조용히 넘기지 않고 raise 한다.
    """
    try:
        segment = filters.format()[1][13][0]
        return segment[0][0][0][0], segment[1][0][0][0]
    except (IndexError, TypeError, KeyError) as e:
        raise ParseFailure(f"f.req 구조에서 공항 코드를 못 찾겠다: {e}") from e


def parse_calendar(payload) -> list[tuple[str, float | None, str | None]]:
    """캘린더 응답에서 (dep_date, price|None, currency) 전량을 뽑는다.

    fli의 SearchDates와 달리 가격 없는 날짜도 버리지 않는다.
    """
    try:
        items = payload[-1]
    except (IndexError, TypeError) as e:
        raise ParseFailure(f"캘린더 응답에 terminal array가 없다: {e}") from e
    if not isinstance(items, list):
        raise ParseFailure(f"terminal array가 list가 아니다: {type(items).__name__}")

    out: list[tuple[str, float | None, str | None]] = []
    for item in items:
        if not (isinstance(item, list) and item and isinstance(item[0], str)):
            continue
        try:
            datetime.strptime(item[0], "%Y-%m-%d")
        except ValueError:
            continue
        price = currency = None
        if len(item) > 2 and isinstance(item[2], list) and item[2]:
            head = item[2][0]
            if isinstance(head, list) and len(head) > 1:
                try:
                    price = float(head[1])
                except (TypeError, ValueError):
                    price = None
            if len(item[2]) > 1:
                currency = extract_currency_from_price_token(item[2][1])
        out.append((item[0], price, currency))
    return out


_session = None


def _get_session():
    """자체 curl_cffi 세션.

    fli의 ``Client.post``를 쓰지 않는 이유: 내부에서 ``raise_for_status()``를
    호출해 응답 객체를 삼키고, tenacity가 3회 재시도한다. 그러면
    (a) 429 본문을 저장할 수 없고 (b) 429일 때 요청을 3배로 낭비한다.
    상태 코드를 직접 보고 판단해야 한다.
    """
    global _session
    if _session is None:
        from curl_cffi import requests as _cr

        _session = _cr.Session()
        _session.headers.update(
            {"content-type": "application/x-www-form-urlencoded;charset=UTF-8"}
        )
    return _session


def fetch_pair(origin: str, dest: str, raw_dir: Path, today: date | None = None) -> CaptureResult:
    """한 쌍에 대해 캘린더 1회 호출. fli 호출은 여기서만 일어난다."""
    today = today or datetime.now(UTC).date()
    from_date = (today + timedelta(days=1)).isoformat()
    to_date = (today + timedelta(days=HORIZON_DAYS)).isoformat()

    filters = _build_filters(origin, dest, from_date, to_date)

    # 와이어 검증은 요청을 보내기 *전에* 한다. 틀린 공항을 조회하고 나서
    # 발견하면 이미 쿼터를 쓴 뒤다.
    wire_o, wire_d = wire_codes(filters)
    res = CaptureResult(origin=origin, dest=dest, status="RUNNING",
                        wire_origin=wire_o, wire_dest=wire_d)
    if wire_o != origin or wire_d != dest:
        raise WireMismatchError(
            f"요청 {origin}->{dest} 인데 와이어는 {wire_o}->{wire_d} "
            "(Airport alias 치환. fli_patch 회귀를 의심해라)",
            res,
        )

    url = with_locale_params(SearchDates.BASE_URL, CURRENCY, POS_LANGUAGE, POS_COUNTRY)
    body_data = f"f.req={filters.encode()}"

    with _DroppedAirportCounter() as counter:
        try:
            response = _get_session().post(
                url, data=body_data, impersonate="chrome", allow_redirects=True, timeout=60
            )
        except Exception as e:  # noqa: BLE001 — 전송 실패
            raise TransportError(f"{origin}->{dest}: {type(e).__name__}: {e}", res) from e

        res.http_status = response.status_code
        body = response.text
        res.raw_bytes = len(body)

        # 원본 응답 전량 저장. 성공/실패 무관 — 429 본문도 남긴다.
        raw_dir.mkdir(parents=True, exist_ok=True)
        raw_file = raw_dir / f"{origin}-{dest}_{response.status_code}.txt"
        raw_file.write_text(body)
        res.raw_path = str(raw_file)

        if response.status_code == 429:
            raise RateLimited(f"{origin}->{dest}: HTTP 429", res)
        if response.status_code != 200:
            raise HttpError(f"{origin}->{dest}: HTTP {response.status_code}", res)

        payload = parse_first_wrb_payload(body)
        if payload is None:
            raise ParseFailure(f"{origin}->{dest}: wrb.fr 페이로드를 못 읽었다", res)

        parsed = parse_calendar(payload)
        res.n_dropped_airport = counter.dropped

    if parsed and res.n_dropped_airport and not any(p is not None for _, p, _ in parsed):
        raise ParseFailure(
            f"{origin}->{dest}: 전 행이 드롭됐다 (dropped={res.n_dropped_airport})", res
        )

    observed_at = db.utc_now()
    res.rows = [
        {
            "capture_id": None,  # 호출부가 채운다
            "observed_at": observed_at,
            "origin": origin,
            "dest": dest,
            "dep_date": dep_date,          # 응답값
            "price": price,                # None -> NULL
            "currency": currency or CURRENCY,
            "pos_country": POS_COUNTRY,
            "trip_type": TRIP_TYPE,
        }
        for dep_date, price, currency in parsed
    ]
    res.n_rows = len(res.rows)
    res.n_priced = sum(1 for r in res.rows if r["price"] is not None)
    # 0행이되 파싱은 성공 -> EMPTY. raise 하지 않는다 (운항 없는 노선).
    res.status = "OK" if res.n_rows else "EMPTY"
    return res


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------


def _partial_fields(exc: CollectError) -> dict:
    """실패한 capture에도 남길 수 있는 정보를 뽑는다.

    wire_origin / http_status / raw_path가 없으면 나중에 원인을 못 캔다.
    """
    res = getattr(exc, "res", None)
    if res is None:
        return {}
    return {
        k: v
        for k, v in {
            "wire_origin": res.wire_origin,
            "wire_dest": res.wire_dest,
            "http_status": res.http_status,
            "raw_path": res.raw_path,
            "raw_bytes": res.raw_bytes,
            "n_dropped_airport": res.n_dropped_airport,
        }.items()
        if v is not None
    }


def rotate_pairs(pairs: list[tuple[str, str]], day: date) -> list[tuple[str, str]]:
    """날짜에 따라 시작 위치를 돌린다.

    연속 429로 run이 중간에 끊기면 항상 뒤쪽 쌍만 굶는다. 매일 시작점을
    옮기면 굶는 쌍이 순환하므로 특정 노선만 영구히 비는 일이 없다.
    날짜 기준이라 같은 날 재실행하면 순서가 같다(재현 가능).
    """
    if not pairs:
        return []
    return pairs[day.toordinal() % len(pairs):] + pairs[: day.toordinal() % len(pairs)]


def run(db_path: Path, pairs=None, spacing: float = REQUEST_SPACING_S,
        limit: int | None = None, rotate: bool = True) -> dict:
    pairs = list(pairs or PAIRS)
    if rotate:
        pairs = rotate_pairs(pairs, datetime.now(UTC).date())
    if limit:
        pairs = pairs[:limit]

    run_id = db.new_id()
    raw_dir = db.ROOT / "data" / "raw" / run_id
    today = datetime.now(UTC).date()
    from_date = (today + timedelta(days=1)).isoformat()
    to_date = (today + timedelta(days=HORIZON_DAYS)).isoformat()

    summary = {"run_id": run_id, "pairs": len(pairs), "ok": 0, "empty": 0,
               "error": 0, "obs": 0, "abandoned": 0}

    with db.SingleWriterLock(db.ROOT / "data" / "collect.lock"):
        conn = db.connect(db_path)
        summary["abandoned"] = db.abandon_stale_captures(conn, run_id)
        if summary["abandoned"]:
            log.warning("이전 run의 미완 capture %d건을 ABANDONED로 마감", summary["abandoned"])

        consecutive_429 = 0
        for i, (origin, dest) in enumerate(pairs):
            capture_id = db.open_capture(
                conn, run_id=run_id, req_origin=origin, req_dest=dest,
                req_from_date=from_date, req_to_date=to_date, horizon_days=HORIZON_DAYS,
                trip_type=TRIP_TYPE, currency=CURRENCY, pos_country=POS_COUNTRY,
                pos_language=POS_LANGUAGE, endpoint=ENDPOINT,
                fli_version=fli_patch.FLI_VERSION,
            )
            try:
                res = fetch_pair(origin, dest, raw_dir, today=today)
            except RateLimited as e:
                consecutive_429 += 1
                db.close_capture(conn, capture_id, "ERROR", error=str(e),
                                 **_partial_fields(e))
                summary["error"] += 1
                log.error("%s (연속 %d/%d)", e, consecutive_429, MAX_CONSECUTIVE_429)
                if consecutive_429 >= MAX_CONSECUTIVE_429:
                    log.error("연속 429 한계 도달. 남은 %d쌍을 포기한다.", len(pairs) - i - 1)
                    break
                time.sleep(spacing * 4)
                continue
            except (WireMismatchError, ParseFailure) as e:
                # fail-closed. capture를 남기고 죽는다.
                db.close_capture(conn, capture_id, "ERROR", error=str(e),
                                 **_partial_fields(e))
                raise
            except (TransportError, HttpError) as e:
                # 일시적 실패로 본다. 그 쌍만 건너뛴다.
                consecutive_429 = 0
                db.close_capture(conn, capture_id, "ERROR", error=str(e),
                                 **_partial_fields(e))
                summary["error"] += 1
                log.error("%s->%s 실패: %s", origin, dest, e)
                time.sleep(spacing)
                continue
            except Exception as e:  # noqa: BLE001 — 예상 못 한 실패
                consecutive_429 = 0
                db.close_capture(conn, capture_id, "ERROR", error=f"{type(e).__name__}: {e}")
                summary["error"] += 1
                log.error("%s->%s 실패: %s", origin, dest, e)
                time.sleep(spacing)
                continue

            consecutive_429 = 0
            for r in res.rows:
                r["capture_id"] = capture_id
            summary["obs"] += db.insert_observations(conn, res.rows)
            db.close_capture(
                conn, capture_id, res.status, n_rows=res.n_rows, n_priced=res.n_priced,
                n_dropped_airport=res.n_dropped_airport, http_status=res.http_status,
                raw_path=res.raw_path, raw_bytes=res.raw_bytes,
                wire_origin=res.wire_origin, wire_dest=res.wire_dest,
            )
            summary["ok" if res.status == "OK" else "empty"] += 1
            log.info("%s->%s %s rows=%d priced=%d", origin, dest, res.status,
                     res.n_rows, res.n_priced)

            if i < len(pairs) - 1:
                time.sleep(spacing)

        conn.close()
    return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="한일 편도 항공권 가격 수집기")
    ap.add_argument("--db", type=Path, default=db.DEFAULT_DB)
    ap.add_argument("--spacing", type=float, default=REQUEST_SPACING_S,
                    help="요청 간격(초). 낮추면 429 위험.")
    ap.add_argument("--limit", type=int, help="앞에서 N쌍만 (디버그용)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    # PAIRS의 모든 코드가 alias 치환 없이 해석되는지 실행 전에 검증한다.
    fli_patch.verify_codes(iata_codes())

    try:
        s = run(args.db, spacing=args.spacing, limit=args.limit)
    except db.AlreadyRunning as e:
        log.error("%s", e)
        return 2
    log.info("run=%s pairs=%d ok=%d empty=%d error=%d obs=%d abandoned=%d",
             s["run_id"], s["pairs"], s["ok"], s["empty"], s["error"], s["obs"], s["abandoned"])
    return 1 if s["error"] and not s["ok"] else 0


if __name__ == "__main__":
    sys.exit(main())
