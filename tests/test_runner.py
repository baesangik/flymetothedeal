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
    BrowserGoneError,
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


def test_adapter_without_route_survey_uses_its_routes(conn):
    adapter = _Adapter(ParseError("x"), routes=(("PUS", "FUK"),))

    discovery = runner.discover_routes(conn, adapter)

    assert discovery.source == "adapter"
    assert [(r.origin, r.destination) for r in discovery.routes] == [("PUS", "FUK")]


class _SurveyAdapter(_Adapter):
    """항공사 노선표(offered)와 제외 뒤 수집 대상(routes)을 따로 주는 어댑터."""

    def __init__(self, offered, excluded=()):
        super().__init__(ParseError("x"), routes=[p for p in offered if p not in excluded])
        self._offered = list(offered)

    def offered_routes(self) -> list[Route]:
        return [Route(self.carrier, o, d) for o, d in self._offered]


def _survey(conn, adapter):
    discovery = runner.discover_routes(conn, adapter)
    runner.record_route_offer(conn, db.new_id(), adapter.carrier, discovery)
    return discovery


def test_route_survey_reports_added_and_removed_routes(conn):
    first = _survey(conn, _SurveyAdapter([("ICN", "KIX"), ("ICN", "NRT"), ("PUS", "FUK")]))
    assert first.first_survey and first.added == [] and first.removed == []

    second = _survey(conn, _SurveyAdapter(
        [("ICN", "KIX"), ("ICN", "NRT"), ("ICN", "CTS")], excluded=[("ICN", "NRT")]
    ))

    assert second.added == ["ICN-CTS"]
    assert second.removed == ["PUS-FUK"]
    assert [(r.origin, r.destination) for r in second.routes] == [
        ("ICN", "KIX"), ("ICN", "CTS"),
    ]
    excluded = conn.execute(
        "SELECT origin || '-' || destination FROM route_offer "
        "WHERE excluded = 1"
    ).fetchall()
    assert [row[0] for row in excluded] == ["ICN-NRT"]


def test_route_survey_shrinking_by_half_is_a_canary(conn):
    _survey(conn, _SurveyAdapter([("ICN", "KIX"), ("ICN", "NRT"), ("ICN", "CTS"),
                                  ("PUS", "FUK"), ("PUS", "KIX")]))

    with pytest.raises(runner.RouteOfferCanary):
        runner.discover_routes(conn, _SurveyAdapter([("ICN", "KIX"), ("ICN", "NRT")]))


def test_route_offer_is_append_only(conn):
    _survey(conn, _SurveyAdapter([("ICN", "KIX")]))
    with pytest.raises(Exception, match="append-only"):
        conn.execute("DELETE FROM route_offer")


def test_route_survey_failure_does_not_fall_back_to_history(conn):
    class BrokenSurvey(_SurveyAdapter):
        def offered_routes(self):
            raise RuntimeError("노선 조사 실패")

    _survey(conn, _SurveyAdapter([("ICN", "KIX")]))
    with pytest.raises(RuntimeError, match="노선 조사 실패"):
        runner.discover_routes(conn, BrokenSurvey([("ICN", "KIX")]))


class _CrashingBrowserAdapter(_Adapter):
    """첫 노선을 받은 뒤 브라우저를 잃는 어댑터(2026-12-20 Chrome 크래시 재현)."""

    def __init__(self, routes):
        super().__init__(ParseError("x"), routes=routes,
                         transport_error="Page.evaluate: Target crashed")
        self.fetched = []

    def fetch(self, o, d, trip_type, pos):
        self.fetched.append((o, d))
        return super().fetch(o, d, trip_type, pos)

    def browser_gone(self):
        return "Chrome 프로세스가 종료됐다(rc=-4)" if self.fetched else None


def test_lost_browser_aborts_carrier_instead_of_trying_next_routes(conn):
    adapter = _CrashingBrowserAdapter([("ICN", "KIX"), ("ICN", "NRT"), ("PUS", "FUK")])

    with pytest.raises(BrowserGoneError, match="남은 2개 노선"):
        runner.collect(conn, adapter, spacing=0)

    assert adapter.fetched == [("ICN", "KIX")]
    # 잃기 전에 받은 원본은 남는다.
    assert conn.execute("SELECT count(*) FROM raw_capture").fetchone()[0] == 1


def test_catch_up_collects_only_routes_not_observed_since(conn):
    """보강 수집은 노선 조사를 새로 하고, 이미 관측된 노선은 다시 요청하지 않는다."""
    first = _SurveyAdapter([("ICN", "KIX"), ("PUS", "FUK")])
    first.exc = NoServiceError("미운항")
    runner.collect(conn, first, spacing=0, routes=[Route("LJ", "ICN", "KIX")])
    since = conn.execute("SELECT min(observed_at) FROM route_snapshot").fetchone()[0]

    fetched = []

    class Recording(_SurveyAdapter):
        def fetch(self, o, d, trip_type, pos):
            fetched.append((o, d))
            return super().fetch(o, d, trip_type, pos)

    again = Recording([("ICN", "KIX"), ("PUS", "FUK")])
    s = runner.collect(conn, again, spacing=0, skip_observed_since=since)

    assert fetched == [("PUS", "FUK")]
    assert s["skipped_done"] == 1 and s["routes"] == 1
    # 노선 조사 자체는 매번 새로 남긴다.
    assert conn.execute("SELECT count(DISTINCT run_id) FROM route_offer").fetchone()[0] == 1


def test_catch_up_ignores_observations_before_the_cutoff(conn):
    first = _Adapter(NoServiceError("미운항"), routes=(("ICN", "KIX"),))
    runner.collect(conn, first, spacing=0)

    fetched = []

    class Recording(_Adapter):
        def fetch(self, o, d, trip_type, pos):
            fetched.append((o, d))
            return super().fetch(o, d, trip_type, pos)

    runner.collect(conn, Recording(NoServiceError("미운항"), routes=(("ICN", "KIX"),)),
                   spacing=0, skip_observed_since="2999-01-01T00:00:00Z")
    assert fetched == [("ICN", "KIX")]


class _Scripted(_Adapter):
    """부를 때마다 다음 결과(가격이 있는 (날짜, 금액) 목록 또는 예외)를 낸다."""

    def __init__(self, *results, offered=(("ICN", "KIX"),), excluded=()):
        super().__init__(None, routes=[p for p in offered if p not in excluded])
        self.results, self.offered, self.clock = list(results), offered, 0

    def offered_routes(self) -> list[Route]:
        return [Route(self.carrier, o, d) for o, d in self.offered]

    def fetch(self, o, d, trip_type, pos):
        self.clock += 1
        return [replace(cap, req_trip_type="RT", req_date_from="2026-09-10",
                        req_date_to="2026-09-20", captured_at=f"2026-09-09T00:00:0{self.clock}Z")
                for cap in super().fetch(o, d, trip_type, pos)]

    def capture_directions(self, cap):
        return [(cap.req_origin, cap.req_destination), (cap.req_destination, cap.req_origin)]

    def parse(self, cap):
        result = self.results[int(cap.captured_at[-2]) - 1]
        if isinstance(result, Exception):
            raise result
        return [
            PriceObs(carrier=self.carrier, origin=o, destination=d, travel_date=day,
                     trip_type=kind, point_of_sale="KOR", currency="KRW",
                     price_kind="calendar", amount=amount)
            for day, amount in result
            for o, d, kind in ((cap.req_origin, cap.req_destination, "RT_OUT"),
                               (cap.req_destination, cap.req_origin, "RT_IN"))
        ]


def _shown(conn, view="price_obs_on_sale"):
    return {(r["origin"], r["travel_date"]): r["amount"] for r in conn.execute(
        f"SELECT * FROM {view} WHERE amount IS NOT NULL")}


@pytest.mark.parametrize("empty", [NoFareError("없음"), NoServiceError("미운항")])
def test_empty_answer_clears_old_prices_in_both_directions(conn, empty):
    """정상 응답이 통째로 비면, 물어본 기간의 옛 가격만 지운다."""
    adapter = _Scripted([("2026-09-12", 100_000), ("2026-09-25", 90_000)], empty)
    runner.collect(conn, adapter, spacing=0)
    assert len(_shown(conn)) == 4
    runner.collect(conn, adapter, spacing=0)

    assert _shown(conn) == {("ICN", "2026-09-25"): 90_000, ("KIX", "2026-09-25"): 90_000}
    gone = conn.execute("SELECT * FROM price_obs WHERE amount IS NULL").fetchall()
    assert len(gone) == 2
    assert all(r["extras"] == '{"absent_from_response": true}' for r in gone)


def test_day_missing_from_answer_clears_only_that_day(conn):
    adapter = _Scripted([("2026-09-12", 100_000), ("2026-09-13", 90_000)],
                        [("2026-09-13", 95_000)])
    runner.collect(conn, adapter, spacing=0)
    runner.collect(conn, adapter, spacing=0)
    assert _shown(conn) == {("ICN", "2026-09-13"): 95_000, ("KIX", "2026-09-13"): 95_000}


def test_parse_failure_does_not_clear_prices(conn):
    """못 읽은 응답은 매진이 아니라 모르는 것이다."""
    adapter = _Scripted([("2026-09-12", 100_000)], ParseError("구조가 바뀌었다"))
    runner.collect(conn, adapter, spacing=0)
    runner.collect(conn, adapter, spacing=0)
    assert len(_shown(conn)) == 2


def test_reparse_keeps_vanished_prices_cleared(conn):
    adapter = _Scripted([("2026-09-12", 100_000)], NoFareError("없음"))
    runner.collect(conn, adapter, spacing=0)
    runner.collect(conn, adapter, spacing=0)
    runner.reparse(conn, adapter)
    assert _shown(conn) == {}


def test_reparsing_an_old_empty_answer_keeps_newer_prices(conn):
    adapter = _Scripted(NoFareError("없음"), [("2026-09-12", 100_000)])
    first = runner.collect(conn, adapter, spacing=0)
    runner.collect(conn, adapter, spacing=0)
    runner.reparse(conn, adapter, run_id=first["run_id"])
    assert len(_shown(conn)) == 2


def test_routes_no_longer_offered_or_excluded_are_hidden(conn):
    """안 파는 노선과 수집에서 뺀 노선은 숨기되 관측은 남긴다."""
    day = [("2026-09-12", 100_000)]
    both = (("ICN", "KIX"), ("ICN", "NRT"))
    runner.collect(conn, _Scripted(day, day, offered=both), spacing=0)
    assert conn.execute("SELECT count(*) FROM price_obs_on_sale").fetchone()[0] == 4

    runner.collect(conn, _Scripted(day, offered=both[:1]), spacing=0)
    assert set(_shown(conn)) == {("ICN", "2026-09-12"), ("KIX", "2026-09-12")}
    assert conn.execute("SELECT count(*) FROM price_obs_on_sale WHERE destination='NRT' "
                        "OR origin='NRT'").fetchone()[0] == 0
    assert len(conn.execute("SELECT * FROM price_obs_latest").fetchall()) == 4

    runner.collect(conn, _Scripted(day, offered=both, excluded=both[:1]), spacing=0)
    assert conn.execute("SELECT count(*) FROM price_obs_on_sale WHERE destination='KIX' "
                        "OR origin='KIX'").fetchone()[0] == 0
