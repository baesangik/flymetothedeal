"""러너 배선 테스트.

여기 어댑터들은 **가격 행을 만들지 않는다**. 진에어 실응답이 없는 상태에서
파싱 결과를 지어내지 않기 위해서다. 그래서 이 파일이 보는 것은 실패 경로와
경계뿐이다: 원본 커밋 순서, 0건의 두 가지 뜻, 미운항 카나리아, 전송 실패.

OK 경로(실제 행이 쌓이는 수집)와 재파싱 테스트는 실응답을 캡처한 뒤에 쓴다.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from ftd import db, runner
from ftd.adapter import (
    NoFareError,
    NoServiceError,
    ParseError,
    PriceObs,
    RawCapture,
    Route,
)
from tests.conftest import bodyless_capture


class _Adapter:
    """parse가 항상 예외를 던지는 어댑터. 행을 지어내지 않는다."""

    carrier = "LJ"
    parser_version = "test-1"

    def __init__(self, exc, routes=(("ICN", "KIX"),), transport_error=None):
        self.exc = exc
        self._routes = list(routes)
        self.transport_error = transport_error
        self.parse_calls = 0

    def routes(self) -> list[Route]:
        return [Route(self.carrier, o, d) for o, d in self._routes]

    def fetch(self, o, d, trip_type, pos) -> list[RawCapture]:
        cap = bodyless_capture(o, d)
        if self.transport_error:
            return [replace(cap, transport_error=self.transport_error)]
        # 본문은 있지만 내용은 파서가 볼 일이 없다(항상 예외를 던진다).
        return [replace(cap, transport_error=None, http_status=200, body=b"")]

    def parse(self, cap: RawCapture):
        self.parse_calls += 1
        raise self.exc


def test_raw_is_committed_even_when_parse_blows_up(conn):
    """파서가 터져도 원본은 남는다. 이게 1층의 존재 이유다.

    노선 하나의 ParseError는 그 노선만 FAILED로 기록하고 실행 전체를
    죽이지 않는다(다른 노선을 계속 돌게 하려는 의도적 설계).
    """
    s = runner.collect(conn, _Adapter(ParseError("구조가 바뀌었다")), spacing=0)

    assert s["failed"] == 1 and s["ok"] == 0
    assert s["failed_routes"] == ["ICN->KIX: ParseError: 구조가 바뀌었다"]
    assert conn.execute("SELECT count(*) FROM raw_capture").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM price_obs").fetchone()[0] == 0


def test_parse_error_never_becomes_no_service(conn):
    """구조를 못 찾은 0건이 '운항 안 함'으로 기록되면 안 된다."""
    s = runner.collect(conn, _Adapter(ParseError("아무것도 못 찾음")), spacing=0)
    assert s["failed"] == 1
    assert conn.execute("SELECT count(*) FROM route_snapshot").fetchone()[0] == 0


def test_one_route_parse_failure_does_not_stop_the_rest(conn):
    """노선 하나가 ParseError로 죽어도 나머지 노선은 계속 수집한다."""

    class OneBroken(_Adapter):
        """ICN-KIX만 파싱이 깨진다. 나머지는 정상 행을 만든다."""

        def parse(self, cap: RawCapture):
            self.parse_calls += 1
            if cap.req_origin == "ICN" and cap.req_destination == "KIX":
                raise ParseError("구조가 바뀌었다")
            return [
                PriceObs(
                    carrier=self.carrier, origin=cap.req_origin,
                    destination=cap.req_destination, travel_date="2026-09-20",
                    trip_type="RT_OUT", point_of_sale="KOR", currency="KRW",
                    price_kind="calendar", amount=100_000, extras={},
                )
            ]

    routes = [("ICN", "KIX"), ("ICN", "NRT")]
    adapter = OneBroken(ParseError("사용 안 함"), routes=routes)

    s = runner.collect(conn, adapter, spacing=0)

    assert adapter.parse_calls == 2  # 두 번째 노선도 실제로 호출됐다
    assert s["failed"] == 1 and s["ok"] == 1
    assert s["failed_routes"] == ["ICN->KIX: ParseError: 구조가 바뀌었다"]
    assert s["rows"] == 1


def test_no_service_is_recorded_as_not_operating(conn):
    """항공사가 미운항을 명시한 경우에만 is_operating=0을 남긴다."""
    s = runner.collect(conn, _Adapter(NoServiceError("해당 노선 판매 없음")), spacing=0)
    assert s["no_service"] == 1 and s["rows"] == 0

    snap = conn.execute("SELECT * FROM route_snapshot").fetchone()
    assert snap["is_operating"] == 0 and snap["n_dates"] == 0


def test_no_fare_keeps_only_raw_without_guessing_service(conn):
    summary = runner.collect(
        conn, _Adapter(NoFareError("판매 운임 없음")), spacing=0
    )

    assert summary["no_fare"] == 1
    assert summary["no_fare_captures"] == 1
    assert summary["rows"] == 0
    assert conn.execute("SELECT count(*) FROM raw_capture").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM price_obs").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM route_snapshot").fetchone()[0] == 0


def test_no_service_records_every_direction_the_capture_covers(conn):
    """한 응답이 왕복 두 방향을 덮으면 미운항도 두 방향 모두의 관측이다.

    제주항공/트리니티는 응답 1건에 O->D와 D->O 달력이 함께 온다. 파싱이 성공한
    날에는 방향별로 snapshot이 두 줄 남으므로, 미운항인 날에만 요청 방향 한 줄만
    남기면 같은 노선의 관측 축이 날마다 달라진다.
    """

    class Bidirectional(_Adapter):
        def capture_directions(self, cap):
            return [
                (cap.req_origin, cap.req_destination),
                (cap.req_destination, cap.req_origin),
            ]

    summary = runner.collect(
        conn, Bidirectional(NoServiceError("조회 결과 없음")), spacing=0
    )

    assert summary["no_service"] == 1
    snapshots = conn.execute(
        "SELECT origin, destination, is_operating, n_dates FROM route_snapshot "
        "ORDER BY origin, destination"
    ).fetchall()
    assert [tuple(row) for row in snapshots] == [
        ("ICN", "KIX", 0, 0),
        ("KIX", "ICN", 0, 0),
    ]


def test_capture_directions_is_optional_and_defaults_to_the_requested_direction(conn):
    runner.collect(conn, _Adapter(NoServiceError("판매 없음")), spacing=0)

    snapshots = conn.execute(
        "SELECT origin, destination FROM route_snapshot"
    ).fetchall()
    assert [tuple(row) for row in snapshots] == [("ICN", "KIX")]


def test_broken_capture_directions_hook_fails_closed(conn):
    """방향 목록이 깨지면 조용히 요청 방향으로 되돌아가지 않는다.

    이 노선은 FAILED로 남고(조용히 요청 방향으로 되돌아가지 않는다), 노선
    하나의 실패이므로 collect() 자체는 더 이상 올리지 않는다.
    """

    class Broken(_Adapter):
        def capture_directions(self, cap):
            return []

    s = runner.collect(conn, Broken(NoServiceError("판매 없음")), spacing=0)
    assert s["failed"] == 1
    assert "capture_directions가 빈 목록을 냈다" in s["failed_routes"][0]


def test_canary_aborts_when_too_many_routes_look_unserved(conn):
    """전 노선이 미운항으로 나오면 노선이 사라진 게 아니라 판정이 깨진 것이다."""
    routes = [("ICN", "KIX"), ("ICN", "NRT"), ("ICN", "FUK"),
              ("ICN", "CTS"), ("ICN", "OKA"), ("PUS", "KIX")]
    adapter = _Adapter(NoServiceError("판매 없음"), routes=routes)

    with pytest.raises(runner.NoServiceCanary):
        runner.collect(conn, adapter, spacing=0)

    # 임계치를 넘은 시점에서 멈춘다. 남은 노선은 때리지 않는다.
    assert adapter.parse_calls == runner.NO_SERVICE_MIN_SAMPLE


def test_canary_tolerates_a_few_unserved_routes(conn):
    """진짜로 안 파는 노선이 몇 개 있는 건 정상이다. 5개 중 1개 = 20%는 통과."""

    class Mixed(_Adapter):
        """ICN-OKA만 미운항. 나머지는 전송 실패라 parse까지 가지 않는다."""

        def fetch(self, o, d, trip_type, pos):
            cap = bodyless_capture(o, d)
            if (o, d) == ("ICN", "OKA"):
                return [replace(cap, transport_error=None, http_status=200, body=b"")]
            return [replace(cap, transport_error="Timeout")]

    routes = [("ICN", "KIX"), ("ICN", "NRT"), ("ICN", "FUK"),
              ("ICN", "CTS"), ("ICN", "OKA")]
    adapter = Mixed(NoServiceError("판매 없음"), routes=routes)

    s = runner.collect(conn, adapter, spacing=0)
    assert (s["no_service"], s["no_body"], s["aborted"]) == (1, 4, False)


def test_transport_failure_leaves_capture_without_body(conn):
    adapter = _Adapter(ParseError("호출되면 안 된다"), transport_error="Timeout")
    s = runner.collect(conn, adapter, spacing=0)

    assert s["no_body"] == 1 and s["rows"] == 0
    assert adapter.parse_calls == 0
    cap = conn.execute("SELECT * FROM raw_capture").fetchone()
    assert cap["transport_error"] == "Timeout" and cap["body_gzip"] is None


def test_single_writer_lock(tmp_path):
    lock = tmp_path / "collect.lock"
    with db.SingleWriterLock(lock):
        with pytest.raises(db.AlreadyRunning):
            with db.SingleWriterLock(lock):
                pass


def test_routes_come_from_adapter_config_without_history_fallback(conn):
    db.insert_raw_capture(conn, "yesterday", bodyless_capture("ICN", "KIX"))
    adapter = _Adapter(ParseError("x"), routes=(("PUS", "FUK"),))

    routes, source = runner.discover_routes(conn, adapter)

    assert source == "config"
    assert [(route.origin, route.destination) for route in routes] == [("PUS", "FUK")]


def test_route_config_failure_does_not_fall_back_to_recent_captures(conn):
    class BrokenConfig(_Adapter):
        def routes(self):
            raise RuntimeError("노선 문서 오류")

    db.insert_raw_capture(conn, "yesterday", bodyless_capture("ICN", "KIX"))
    with pytest.raises(RuntimeError, match="노선 문서 오류"):
        runner.discover_routes(conn, BrokenConfig(ParseError("x")))
