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
from ftd.adapter import AdapterError, NoServiceError, ParseError, RawCapture, Route
from ftd.browser import BotChallengeError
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
    """파서가 터져도 원본은 남는다. 이게 1층의 존재 이유다."""
    with pytest.raises(ParseError):
        runner.collect(conn, _Adapter(ParseError("구조가 바뀌었다")), spacing=0)

    assert conn.execute("SELECT count(*) FROM raw_capture").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM price_obs").fetchone()[0] == 0


def test_parse_error_never_becomes_no_service(conn):
    """구조를 못 찾은 0건이 '운항 안 함'으로 기록되면 안 된다."""
    with pytest.raises(ParseError):
        runner.collect(conn, _Adapter(ParseError("아무것도 못 찾음")), spacing=0)
    assert conn.execute("SELECT count(*) FROM route_snapshot").fetchone()[0] == 0


def test_no_service_is_recorded_as_not_operating(conn):
    """항공사가 미운항을 명시한 경우에만 is_operating=0을 남긴다."""
    s = runner.collect(conn, _Adapter(NoServiceError("해당 노선 판매 없음")), spacing=0)
    assert s["no_service"] == 1 and s["rows"] == 0

    snap = conn.execute("SELECT * FROM route_snapshot").fetchone()
    assert snap["is_operating"] == 0 and snap["n_dates"] == 0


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
    """방향 목록이 깨지면 조용히 요청 방향으로 되돌아가지 않는다."""

    class Broken(_Adapter):
        def capture_directions(self, cap):
            return []

    with pytest.raises(AdapterError):
        runner.collect(conn, Broken(NoServiceError("판매 없음")), spacing=0)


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


class _RouteDiscoveryFails(_Adapter):
    """노선 탐색만 실패하는 어댑터. 진에어가 배너에 클릭이 막힌 상황이다."""

    primary_endpoint = "fare_calendar"

    def __init__(self, exc, discovery_error):
        super().__init__(exc)
        self.discovery_error = discovery_error

    def routes(self):
        raise self.discovery_error

    def airport_rows(self):
        raise AssertionError("탐색이 실패했으면 공항 마스터도 건드리면 안 된다")


def test_route_discovery_failure_falls_back_to_recent_captures(conn):
    # 어제 실제로 수집해 둔 노선이 있으면 그걸로 이어간다.
    db.insert_raw_capture(conn, "yesterday", bodyless_capture("ICN", "KIX"))
    db.insert_raw_capture(conn, "yesterday", bodyless_capture("PUS", "FUK"))

    adapter = _RouteDiscoveryFails(ParseError("x"), RuntimeError("배너에 가려 클릭 실패"))
    routes, source = runner.discover_routes(conn, adapter)

    assert source == "cache"
    assert [(r.origin, r.destination) for r in routes] == [("ICN", "KIX"), ("PUS", "FUK")]


def test_route_discovery_failure_without_history_still_fails(conn):
    adapter = _RouteDiscoveryFails(ParseError("x"), RuntimeError("배너에 가려 클릭 실패"))
    with pytest.raises(RuntimeError, match="배너에 가려"):
        runner.discover_routes(conn, adapter)


def test_bot_challenge_never_falls_back(conn):
    db.insert_raw_capture(conn, "yesterday", bodyless_capture("ICN", "KIX"))
    adapter = _RouteDiscoveryFails(ParseError("x"), BotChallengeError("차단"))
    with pytest.raises(BotChallengeError):
        runner.discover_routes(conn, adapter)


def test_reverse_direction_captures_do_not_become_routes(conn):
    """진에어의 calendar_rt_in은 같은 왕복의 귀국 구간이지 수집 노선이 아니다."""
    db.insert_raw_capture(
        conn, "yesterday",
        replace(bodyless_capture("ICN", "KIX"), endpoint="calendar_rt_out"),
    )
    db.insert_raw_capture(
        conn, "yesterday",
        replace(bodyless_capture("KIX", "ICN"), endpoint="calendar_rt_in"),
    )
    assert db.recent_routes(conn, "LJ", "calendar_rt_out", 7) == [("ICN", "KIX")]
    assert db.recent_routes(conn, "LJ", None, 7) == [("ICN", "KIX"), ("KIX", "ICN")]


def test_recent_routes_ignores_old_captures(conn):
    old = replace(bodyless_capture("ICN", "KIX"), captured_at="2020-01-01T00:00:00Z")
    db.insert_raw_capture(conn, "ancient", old)
    assert db.recent_routes(conn, "LJ", "fare_calendar", 7) == []
