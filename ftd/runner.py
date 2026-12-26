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
from datetime import datetime, timedelta, timezone

from ftd import db
from ftd.adapter import (
    AdapterError,
    BrowserGoneError,
    CarrierAdapter,
    NoFareError,
    NoServiceError,
    Observed,
    ParseError,
    RawCapture,
    Route,
    utc_now,
)
log = logging.getLogger("ftd.runner")

#: 노선 사이 기본 간격(초). 항공사 쪽을 몰아치지 않는다.
REQUEST_SPACING_S = 5.0

#: 카나리아: 한 실행에서 "미운항" 판정 비율이 이 값을 넘으면 중단한다.
#: 진짜로 안 파는 노선이 몇 개 있는 건 정상이지만, 절반이 미운항으로 나오면
#: 노선이 사라진 게 아니라 우리 판정이 깨진 것이다.
MAX_NO_SERVICE_RATIO = 0.2
#: 비율을 보기 전에 최소 이만큼은 관측한다(노선 2개짜리 실행에서 오발동 방지).
NO_SERVICE_MIN_SAMPLE = 5

#: 노선 조사 카나리아: 항공사가 제시한 노선 수가 직전 조사의 이 비율 밑으로
#: 떨어지면 중단한다. 노선이 한꺼번에 반 넘게 없어지는 건 단항이 아니라 화면
#: 구조가 바뀌어 우리가 못 읽은 것일 가능성이 높다.
MIN_OFFER_RATIO = 0.5

#: ``plan``이 있는 어댑터에 돌려주는 과거 관측의 범위.
PLAN_HISTORY = timedelta(days=7)

class NoServiceCanary(RuntimeError):
    """미운항 판정이 너무 많다. 수집을 중단한다."""


class RouteOfferCanary(RuntimeError):
    """노선 조사 결과가 직전보다 너무 많이 줄었다. 수집을 중단한다."""


@dataclass
class RouteDiscovery:
    """이번 실행의 수집 대상과 직전 노선 조사 대비 변화."""

    routes: list[Route]
    source: str
    offered: list[Route] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    first_survey: bool = False


@dataclass
class RouteResult:
    route: Route
    trip_type: str
    pos: str
    capture_ids: list[str] = field(default_factory=list)
    n_rows: int = 0
    n_priced: int = 0
    n_no_fare_captures: int = 0
    status: str = "OK"          # OK | NO_FARE | NO_SERVICE | NO_BODY | FAILED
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


def _clear_vanished(conn: sqlite3.Connection, adapter: CarrierAdapter, capture_id: str,
                    cap: RawCapture, rows: list) -> int:
    """정상 응답에서 빠진 날의 옛 가격을 "가격 없음" 행으로 덮는다.

    ``ParseError``나 본문 없는 응답에는 부르지 않는다. 그건 매진이 아니라 모르는 것이다.
    """
    gone = db.vanished_fares(conn, cap, capture_directions(adapter, cap), rows)
    if gone:
        log.info("%s %s->%s %s..%s: 응답에서 사라진 가격 %d건을 가격 없음으로 기록",
                 adapter.carrier, cap.req_origin, cap.req_destination,
                 cap.req_date_from, cap.req_date_to, len(gone))
    return _commit_rows(conn, capture_id, cap.captured_at, adapter, gone)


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
    이 함수는 그 노선 자체를 중단할 뿐이다 — 호출자인 :func:`collect`가 노선
    단위로 잡아서 다음 노선으로 넘어간다. ``NoServiceError``는 항공사가
    미운항을 명시한 경우에만 ``route_snapshot.is_operating=0``으로 남긴다.
    ``NoFareError``는 판매 가능한 운임이 없다는 것만 확실하고 운항 여부는
    불명확한 경우다. raw만 보존하고 가격이나 노선 snapshot은 쓰지 않는다.
    다만 정상 응답(위 둘 포함)에서 전에 가격이 있던 날이 빠졌으면 그날을
    ``amount=NULL``로 덮는다(:func:`_clear_vanished`).
    구조를 못 찾은 0건은 여기 오지 않는다(어댑터가 ``ParseError``로 던진다).
    """
    res = RouteResult(Route(adapter.carrier, origin, destination), trip_type, pos)
    had_no_body = False
    had_no_fare = False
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
        except NoFareError as e:
            had_no_fare = True
            res.n_no_fare_captures += 1
            res.error = str(e)
            res.n_rows += _clear_vanished(conn, adapter, capture_id, cap, [])
            log.info("%s %s->%s 판매 운임 없음(운항 여부 불명): %s",
                     adapter.carrier, origin, destination, e)
            continue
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
            res.n_rows += _clear_vanished(conn, adapter, capture_id, cap, [])
            log.info("%s %s->%s 미운항(항공사 응답): %s",
                     adapter.carrier, origin, destination, e)
            continue

        # 3) 행 커밋.
        had_rows = True
        res.n_rows += _commit_rows(conn, capture_id, cap.captured_at, adapter, rows)
        res.n_rows += _clear_vanished(conn, adapter, capture_id, cap, rows)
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
    elif had_no_fare:
        res.status = "NO_FARE"

    return res


def _route_text(pair: tuple[str, str]) -> str:
    return f"{pair[0]}-{pair[1]}"


def discover_routes(conn: sqlite3.Connection, adapter: CarrierAdapter) -> RouteDiscovery:
    """항공사가 지금 파는 노선을 조사해 이번 수집 대상을 정한다.

    ``adapter.offered_routes()``가 있으면 그 노선표에서 ``adapter.routes()``(제외
    정책 적용 결과)를 수집한다. 직전 조사와 비교해 생기거나 사라진 노선을
    돌려준다. 조사에 실패하면 과거 이력으로 폴백하지 않고 그대로 실패한다.
    노선 수가 직전의 :data:`MIN_OFFER_RATIO` 밑으로 줄면
    :class:`RouteOfferCanary`로 중단한다.

    기록(``route_offer``)은 하지 않는다. 공항 마스터가 채워진 뒤
    :func:`record_route_offer`로 남긴다.
    """
    offered_routes = getattr(adapter, "offered_routes", None)
    if not callable(offered_routes):
        return RouteDiscovery(list(adapter.routes()), "adapter")

    offered = list(offered_routes())
    routes = list(adapter.routes())
    current = {(r.origin, r.destination) for r in offered}
    previous = db.last_route_offer(conn, adapter.carrier)
    if previous is None:
        return RouteDiscovery(routes, "discovered", offered, first_survey=True)
    if len(current) < len(previous) * MIN_OFFER_RATIO:
        raise RouteOfferCanary(
            f"{adapter.carrier} 노선 조사 결과 {len(current)}개가 직전 {len(previous)}개의 "
            f"{MIN_OFFER_RATIO:.0%} 미만이다. 화면 구조가 바뀌었을 가능성이 높다. 중단한다."
        )
    return RouteDiscovery(
        routes, "discovered", offered,
        added=[_route_text(p) for p in sorted(current - previous)],
        removed=[_route_text(p) for p in sorted(previous - current)],
    )


def record_route_offer(conn: sqlite3.Connection, run_id: str, carrier: str,
                       discovery: RouteDiscovery) -> None:
    if not discovery.offered:
        return
    collected = {(r.origin, r.destination) for r in discovery.routes}
    excluded = {
        (r.origin, r.destination) for r in discovery.offered
    } - collected
    db.insert_route_offer(conn, run_id, utc_now(), carrier, discovery.offered, excluded)


def observed_requests(conn: sqlite3.Connection, adapter: CarrierAdapter,
                      since: str) -> list[Observed]:
    """``since`` 이후 결과를 받은 요청들. 읽지 못한 응답은 뺀다.

    운임 없음은 가격 행이 없으므로, 행이 없는 원본만 다시 파싱해 가른다.
    """
    observed = []
    for cap, has_rows in db.captures_since(conn, adapter.carrier, since):
        if not has_rows:
            try:
                adapter.parse(db.load_capture(conn, cap["capture_id"]))
            except (NoFareError, NoServiceError):
                pass
            except AdapterError:
                continue
        observed.append(Observed(cap["req_origin"], cap["req_destination"],
                                 cap["req_date_from"], cap["captured_at"],
                                 cap["request_url"]))
    return observed


def collect(conn: sqlite3.Connection, adapter: CarrierAdapter, routes=None,
            trip_type: str = "OW", pos: str = "KOR",
            spacing: float = REQUEST_SPACING_S,
            skip_observed_since: str | None = None) -> dict:
    """어댑터의 노선을 순회 수집한다.

    ``skip_observed_since``(UTC ISO8601)를 주면 보강 수집이다. 노선 조사는
    그대로 새로 하고, 그 시각 이후 ``route_snapshot``이 이미 있는 노선은
    다시 요청하지 않는다. 항공사 전체 실패, 노선 조사에서 잘못 빠진 노선,
    통째로 실패한 노선을 같은 날 다시 채우려는 것이다.
    """
    if routes is not None:
        discovery = RouteDiscovery(list(routes), "caller")
    else:
        discovery = discover_routes(conn, adapter)
    routes, routes_from = discovery.routes, discovery.source
    skipped_done = 0
    plan = getattr(adapter, "plan", None)
    if plan is not None:
        # 노선 하나가 여러 실행에 걸치므로 노선 단위로 건너뛰지 않는다.
        history = (datetime.now(timezone.utc) - PLAN_HISTORY).strftime("%Y-%m-%dT%H:%M:%SZ")
        pending = plan(routes, observed_requests(conn, adapter, history),
                       skip_observed_since)
        skipped_done = len(routes) - len(pending)
        routes = pending
    elif skip_observed_since is not None:
        done = db.routes_observed_since(conn, adapter.carrier, skip_observed_since)
        pending = [r for r in routes if (r.origin, r.destination) not in done]
        skipped_done = len(routes) - len(pending)
        log.info("%s 보강 수집: %d개 중 %d개는 %s 이후 관측이 있어 건너뛰고 %d개 수집",
                 adapter.carrier, len(routes), skipped_done, skip_observed_since,
                 len(pending))
        routes = pending
    if discovery.first_survey:
        log.info("%s 첫 노선 조사: %d개 노선(수집 %d개)", adapter.carrier,
                 len(discovery.offered), len(routes))
    for text in discovery.added:
        log.info("%s 새 노선: %s", adapter.carrier, text)
    for text in discovery.removed:
        log.info("%s 사라진 노선: %s", adapter.carrier, text)

    # 공항 이름/국가는 항공사 응답으로만 채운다. 조사한 노선표 전체의 공항이
    # 마스터에 있어야 route_offer를 남길 수 있다(FK).
    required_airports = {
        code
        for route in (discovery.offered or routes)
        for code in (route.origin, route.destination)
    }
    missing_airports = required_airports - db.known_airports(conn)
    if missing_airports:
        airport_rows = getattr(adapter, "airport_rows", None)
        if not callable(airport_rows):
            raise AdapterError(
                f"{adapter.carrier} 중앙 노선 문서의 미등록 공항을 채울 방법이 없다: "
                f"{sorted(missing_airports)}"
            )
        db.upsert_airports(conn, airport_rows())
        still_missing = required_airports - db.known_airports(conn)
        if still_missing:
            raise AdapterError(
                f"{adapter.carrier} 항공사 공항 응답에 중앙 노선 문서의 공항이 없다: "
                f"{sorted(still_missing)}"
            )
    run_id = db.new_id()
    record_route_offer(conn, run_id, adapter.carrier, discovery)
    summary = {"run_id": run_id, "routes": len(routes), "routes_from": routes_from,
               "skipped_done": skipped_done,
               "offered": len(discovery.offered),
               "routes_added": discovery.added, "routes_removed": discovery.removed,
               "ok": 0, "no_fare": 0, "no_service": 0,
               "no_body": 0, "failed": 0, "no_fare_captures": 0,
               "captures": 0, "rows": 0, "aborted": False, "failed_routes": [],
               "deferred": 0}

    out_of_calls = getattr(adapter, "out_of_calls", None)
    for i, route in enumerate(routes):
        if out_of_calls is not None and out_of_calls():
            summary["deferred"] = len(routes) - i
            log.info("%s 이번 실행의 요청 횟수를 다 썼다. 남은 %d개 노선은 다음 실행에서 "
                     "잇는다", adapter.carrier, summary["deferred"])
            break
        try:
            res = collect_route(conn, adapter, run_id, route.origin, route.destination,
                                trip_type, pos)
        except BrowserGoneError:
            summary["aborted"] = True
            raise
        except Exception as exc:
            # 노선 하나의 fail-closed 실패가 나머지 노선까지 끌고 내려가지 않게
            # 여기서 잡는다. raw는 이미 커밋돼 있고(collect_route 1단계),
            # 이 노선의 가격 행은 쓰지 않은 채 다음 노선으로 넘어간다. 카나리아와
            # 달리 이건 항공사 전체가 아니라 이 노선 하나만 조용히 넘기면 안
            # 되므로 ERROR로 크게 남기고 summary에도 남긴다.
            log.exception("%s %s->%s 노선 수집 실패, 다음 노선으로 진행",
                          adapter.carrier, route.origin, route.destination)
            res = RouteResult(route, trip_type, pos, status="FAILED",
                              error=f"{type(exc).__name__}: {exc}")
            summary["failed_routes"].append(
                f"{route.origin}->{route.destination}: {res.error}"
            )

        if (res.status == "OK" and not res.capture_ids
                and out_of_calls is not None and out_of_calls()):
            summary["deferred"] = len(routes) - i
            break

        summary["captures"] += len(res.capture_ids)
        summary["rows"] += res.n_rows
        summary["no_fare_captures"] += res.n_no_fare_captures
        summary[{
            "OK": "ok", "NO_FARE": "no_fare",
            "NO_SERVICE": "no_service", "NO_BODY": "no_body",
            "FAILED": "failed",
        }[res.status]] += 1

        # 브라우저를 잃었으면 남은 노선을 돌지 않는다. 죽은 연결에 다음 요청을
        # 보내면 예외 없이 멈출 수 있다. 원격 호출 없는 로컬 상태 검사다.
        browser_gone = getattr(adapter, "browser_gone", None)
        reason = browser_gone() if browser_gone is not None else None
        if reason:
            summary["aborted"] = True
            raise BrowserGoneError(
                f"{adapter.carrier} {route.origin}->{route.destination} 수집 중 "
                f"브라우저를 잃었다({reason}). 남은 {len(routes) - i - 1}개 노선은 "
                "이번 실행에서 빼고 이 항공사를 중단한다."
            )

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
    stats = {"captures": 0, "rows": 0, "no_fare": 0, "no_service": 0,
             "parser_version": adapter.parser_version}
    for cap in db.iter_captures(conn, carrier=adapter.carrier, run_id=run_id, endpoint=endpoint):
        stats["captures"] += 1
        try:
            rows = adapter.parse(cap)
        except NoFareError:
            stats["no_fare"] += 1
            rows = []
        except NoServiceError:
            stats["no_service"] += 1
            rows = []
        except ParseError:
            log.error("재파싱 실패: capture_id=%s", cap.capture_id)
            raise
        stats["rows"] += _commit_rows(conn, cap.capture_id, cap.captured_at, adapter, rows)
        stats["rows"] += _clear_vanished(conn, adapter, cap.capture_id, cap, rows)
    return stats
