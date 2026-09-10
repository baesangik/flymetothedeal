"""수집 러너. 어댑터와 DB를 잇는다.

순서가 핵심이다::

    fetch  ->  raw 커밋  ->  parse  ->  rows 커밋

raw를 먼저 커밋해야 파서가 터져도 응답이 남는다. 남아 있으면 파서를 고친 뒤
:func:`reparse`로 재수집 없이 다시 파싱할 수 있다.

이 모듈은 네트워크를 직접 만지지 않는다. 항공사와 대화하는 곳은 어댑터
경계 뒤이다.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field

from ftd import db
from ftd.adapter import (
    AdapterError,
    CarrierAdapter,
    NoServiceError,
    ParseError,
    RawCapture,
    Route,
)
from ftd.browser import BotChallengeError

log = logging.getLogger("ftd.runner")

#: 노선 사이 기본 간격(초). 항공사 쪽을 몰아치지 않는다.
REQUEST_SPACING_S = 5.0

#: 카나리아: 한 실행에서 "미운항" 판정 비율이 이 값을 넘으면 중단한다.
#: 진짜로 안 파는 노선이 몇 개 있는 건 정상이지만, 절반이 미운항으로 나오면
#: 노선이 사라진 게 아니라 우리 판정이 깨진 것이다.
MAX_NO_SERVICE_RATIO = 0.2
#: 비율을 보기 전에 최소 이만큼은 관측한다(노선 2개짜리 실행에서 오발동 방지).
NO_SERVICE_MIN_SAMPLE = 5

#: 노선 탐색이 실패했을 때 폴백으로 인정할 최근 수집 기록의 최대 나이(일).
ROUTE_FALLBACK_MAX_AGE_DAYS = 7


class NoServiceCanary(RuntimeError):
    """미운항 판정이 너무 많다. 수집을 중단한다."""


@dataclass
class RouteResult:
    route: Route
    trip_type: str
    pos: str
    capture_ids: list[str] = field(default_factory=list)
    n_rows: int = 0
    n_priced: int = 0
    status: str = "OK"          # OK | NO_SERVICE | NO_BODY
    error: str | None = None


def _commit_rows(conn: sqlite3.Connection, capture_id: str, observed_at: str,
                 adapter: CarrierAdapter, rows: list) -> int:
    """행 커밋을 한 트랜잭션으로 묶는다. 절반만 들어가는 일이 없게."""
    conn.execute("BEGIN")
    try:
        n = db.insert_price_obs(conn, capture_id, observed_at, adapter.parser_version, rows)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return n


def capture_directions(adapter: CarrierAdapter, cap: RawCapture) -> list[tuple[str, str]]:
    """capture 1건이 덮는 실제 구간 방향들.

    한 응답에 왕복 두 방향이 함께 오는 항공사가 있다(제주항공의 ``tripRoute``
    2구간, 트리니티의 ``OW``/``RT`` 맵). 그런 어댑터는 선택 메서드
    ``capture_directions``로 그 사실을 알린다. 없으면 요청 방향 하나다.
    """
    hook = getattr(adapter, "capture_directions", None)
    if not callable(hook):
        return [(cap.req_origin, cap.req_destination)]
    directions: list[tuple[str, str]] = []
    for item in hook(cap):
        pair = tuple(item)
        if len(pair) != 2 or not all(isinstance(code, str) and code for code in pair):
            raise AdapterError(
                f"{adapter.carrier} capture_directions가 (origin, destination) 쌍이 "
                f"아닌 값을 냈다: {item!r}"
            )
        if pair not in directions:
            directions.append(pair)
    if not directions:
        raise AdapterError(f"{adapter.carrier} capture_directions가 빈 목록을 냈다")
    return directions


def _insert_route_snapshots(conn: sqlite3.Connection, capture_id: str,
                            observed_at: str, rows: list) -> None:
    """한 capture에 여러 실제 방향이 있으면 방향별 snapshot을 남긴다.

    진에어는 왕복 두 방향을 HTTP 응답 두 개로 주지만 제주항공은 한 응답에
    RT_OUT/RT_IN 행을 함께 준다. raw_capture는 HTTP 요청 1회당 1행으로 유지하고,
    route_snapshot만 행의 실제 origin/destination으로 묶는다.
    """
    groups = defaultdict(list)
    for row in rows:
        groups[(row.origin, row.destination)].append(row)
    for (origin, destination), route_rows in sorted(groups.items()):
        db.insert_route_snapshot(
            conn, capture_id, observed_at, route_rows[0].carrier,
            origin, destination, route_rows,
        )


def collect_route(conn: sqlite3.Connection, adapter: CarrierAdapter, run_id: str,
                  origin: str, destination: str, trip_type: str, pos: str) -> RouteResult:
    """노선 1개를 수집한다.

    ``ParseError``는 fail-closed로 그대로 올린다(raw는 이미 커밋돼 있다).
    ``NoServiceError``만 죽이지 않는다 — 항공사가 미운항을 명시한 경우이고,
    운항이 없는 노선은 실제로 있다. 이때만 ``route_snapshot``에
    ``is_operating=0``으로 남긴다. 구조를 못 찾은 0건은 여기 오지 않는다
    (어댑터가 ParseError로 던진다).
    """
    res = RouteResult(Route(adapter.carrier, origin, destination), trip_type, pos)
    had_no_body = False
    had_no_service = False
    had_rows = False

    for cap in adapter.fetch(origin, destination, trip_type, pos):
        # 1) raw 먼저 커밋. 파싱이 터져도 여기까지는 남는다.
        capture_id = db.insert_raw_capture(conn, run_id, cap)
        res.capture_ids.append(capture_id)

        if cap.body is None:
            had_no_body = True
            res.error = cap.transport_error or f"HTTP {cap.http_status}"
            log.error("%s %s->%s: 본문 없음 (%s)", adapter.carrier, origin, destination, res.error)
            continue

        # 2) 파싱. 순수함수 — 여기서 네트워크가 일어나면 안 된다.
        try:
            rows = adapter.parse(cap)
        except NoServiceError as e:
            had_no_service = True
            res.error = str(e)
            # 이 capture가 덮는 방향 전부에 남긴다. 한 응답이 왕복 두 방향을
            # 함께 덮는데 요청 방향만 남기면, 성공한 날에는 양방향 snapshot이
            # 있고 미운항인 날에는 한 방향만 있어 관측 축이 어긋난다.
            for snap_origin, snap_destination in capture_directions(adapter, cap):
                db.insert_route_snapshot(conn, capture_id, cap.captured_at,
                                         adapter.carrier, snap_origin,
                                         snap_destination, [])
            log.info("%s %s->%s 미운항(항공사 응답): %s",
                     adapter.carrier, origin, destination, e)
            continue

        # 3) 행 커밋.
        had_rows = True
        res.n_rows += _commit_rows(conn, capture_id, cap.captured_at, adapter, rows)
        res.n_priced += sum(1 for r in rows if r.amount is not None)
        _insert_route_snapshots(conn, capture_id, cap.captured_at, rows)

    # 한 노선이 여러 월 capture로 구성될 수 있다. 일부 월만 미운항이어도 다른
    # 월에 행이 있으면 노선 전체는 OK다. 반면 본문 없는 월이 하나라도 있으면
    # 기간이 불완전하므로 NO_BODY를 우선한다.
    if had_no_body:
        res.status = "NO_BODY"
    elif had_rows:
        res.status = "OK"
        res.error = None
    elif had_no_service:
        res.status = "NO_SERVICE"

    return res


def discover_routes(conn: sqlite3.Connection,
                    adapter: CarrierAdapter) -> tuple[list[Route], str]:
    """수집할 노선 목록과 그 출처를 정한다.

    노선표는 항공사 UI에서 읽는 게 원칙이다. 하지만 그 단계는 DOM에 가장 많이
    기대는 부분이고, 여기서 죽으면 원본을 **한 건도** 못 남긴 채 그날 수집 전체가
    사라진다. 실제로 진에어에서 공지 배너가 버튼을 가려 클릭이 타임아웃 나면서
    그렇게 됐다.

    그래서 탐색이 실패하면 최근에 실제로 수집한 노선으로 이어서 간다. 추측한
    노선표가 아니라 ``raw_capture``에 원본이 남아 있는 것만 쓰고, 출처를
    summary에 남긴다. 봇 차단은 폴백하지 않는다 — 그 상태에서는 가격 요청도
    어차피 막힌다.
    """
    try:
        return list(adapter.routes()), "adapter"
    except BotChallengeError:
        raise
    except Exception as exc:
        cached = db.recent_routes(
            conn, adapter.carrier,
            getattr(adapter, "primary_endpoint", None),
            ROUTE_FALLBACK_MAX_AGE_DAYS,
        )
        if not cached:
            raise
        log.error(
            "%s 노선 탐색 실패(%s: %s). 최근 %d일 수집 기록의 노선 %d개로 이어간다.",
            adapter.carrier, type(exc).__name__, exc,
            ROUTE_FALLBACK_MAX_AGE_DAYS, len(cached),
        )
        return [Route(adapter.carrier, o, d) for o, d in cached], "cache"


def collect(conn: sqlite3.Connection, adapter: CarrierAdapter, routes=None,
            trip_type: str = "OW", pos: str = "KOR",
            spacing: float = REQUEST_SPACING_S) -> dict:
    """어댑터의 노선을 순회 수집한다."""
    if routes is not None:
        routes, routes_from = list(routes), "caller"
    else:
        routes, routes_from = discover_routes(conn, adapter)
    airport_rows = getattr(adapter, "airport_rows", None)
    if routes_from == "adapter" and callable(airport_rows):
        # 항공사가 내려준 공항 선택 데이터만 마스터에 반영한다. 탐색이 실패해
        # 폴백으로 온 경우에는 그 데이터가 없으므로 마스터도 건드리지 않는다.
        db.upsert_airports(conn, airport_rows())
    run_id = db.new_id()
    summary = {"run_id": run_id, "routes": len(routes), "routes_from": routes_from,
               "ok": 0, "no_service": 0,
               "no_body": 0, "captures": 0, "rows": 0, "aborted": False}

    for i, route in enumerate(routes):
        res = collect_route(conn, adapter, run_id, route.origin, route.destination,
                            trip_type, pos)
        summary["captures"] += len(res.capture_ids)
        summary["rows"] += res.n_rows
        summary[{"OK": "ok", "NO_SERVICE": "no_service", "NO_BODY": "no_body"}[res.status]] += 1

        seen = i + 1
        ratio = summary["no_service"] / seen
        if seen >= NO_SERVICE_MIN_SAMPLE and ratio > MAX_NO_SERVICE_RATIO:
            summary["aborted"] = True
            raise NoServiceCanary(
                f"{seen}개 중 {summary['no_service']}개가 미운항 판정"
                f"({ratio:.0%} > {MAX_NO_SERVICE_RATIO:.0%}). "
                "노선이 사라진 게 아니라 판정이 깨졌을 가능성이 높다. 중단한다."
            )

        if spacing and i < len(routes) - 1:
            time.sleep(spacing)
    return summary


def reparse(conn: sqlite3.Connection, adapter: CarrierAdapter, run_id: str | None = None,
            endpoint: str | None = None) -> dict:
    """저장된 원본을 다시 파싱해 price_obs에 새 버전으로 append 한다.

    기존 행은 고치지 않는다(append-only). 같은 자연키가 새 parser_version으로
    한 번 더 쌓이고, 읽는 쪽은 ``price_obs_latest`` 뷰로 최신 것만 본다.
    """
    stats = {"captures": 0, "rows": 0, "no_service": 0,
             "parser_version": adapter.parser_version}
    for cap in db.iter_captures(conn, carrier=adapter.carrier, run_id=run_id, endpoint=endpoint):
        stats["captures"] += 1
        try:
            rows = adapter.parse(cap)
        except NoServiceError:
            stats["no_service"] += 1
            continue
        except ParseError:
            log.error("재파싱 실패: capture_id=%s", cap.capture_id)
            raise
        stats["rows"] += _commit_rows(conn, cap.capture_id, cap.captured_at, adapter, rows)
    return stats
