"""진에어에서 직접 저장한 왕복 달력 응답으로 검증한다."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from ftd import runner
from ftd.adapter import (
    CarrierAdapter,
    NonIntegerAmountError,
    ParseError,
    RawCapture,
    Route,
)
from ftd.jinair_adapter import JinAirAdapter, UnsupportedRequest

RAW = Path(__file__).parent / "fixtures" / "raw"
OUT = RAW / "jinair_icnkix_rt_20260909.json"
IN = RAW / "jinair_kixicn_rt_20260909.json"


def _capture(path: Path, *, inbound: bool = False) -> RawCapture:
    return RawCapture(
        carrier="LJ",
        endpoint="calendar_rt_in" if inbound else "calendar_rt_out",
        captured_at="2026-09-09T00:00:00Z",
        request_url=(
            "https://fare.jinair.com/KIXICN/RT/KOR/KRW/totalamounts.json"
            if inbound
            else "https://fare.jinair.com/ICNKIX/RT/KOR/KRW/totalamounts.json"
        ),
        req_origin="KIX" if inbound else "ICN",
        req_destination="ICN" if inbound else "KIX",
        req_trip_type="RT",
        req_pos="KOR",
        req_currency="KRW",
        req_date_from="2026-09-09",
        req_date_to="2027-03-07",
        parser_version=JinAirAdapter.parser_version,
        http_status=200,
        content_type="application/json;charset=utf-8",
        body=path.read_bytes(),
    )


def test_satisfies_carrier_adapter_protocol_without_starting_browser(tmp_path):
    adapter = JinAirAdapter(profile_dir=tmp_path / "profile")
    assert isinstance(adapter, CarrierAdapter)


def test_parse_real_round_trip_component_arrays():
    adapter = JinAirAdapter(profile_dir=None)
    out = adapter.parse(_capture(OUT))
    incoming = adapter.parse(_capture(IN, inbound=True))

    # 요청 창(180일)을 통째로 채운다. 응답에 실린 날짜는 176/178개고,
    # 나머지는 "달력 목록에 없었다"는 근거를 달고 amount=None으로 남는다.
    assert len(out) == 180
    assert len(incoming) == 180
    assert sum(1 for r in out if r.amount is not None) == 176
    assert sum(1 for r in incoming if r.amount is not None) == 178
    assert {r.trip_type for r in out} == {"RT_OUT"}
    assert {r.trip_type for r in incoming} == {"RT_IN"}
    assert all(r.pair_date is None and r.itinerary_key is None for r in out + incoming)

    out_by_date = {r.travel_date: r.amount for r in out}
    in_by_date = {r.travel_date: r.amount for r in incoming}
    assert out_by_date["2026-09-15"] == 78_000
    assert in_by_date["2026-09-22"] == 111_900


def test_real_components_preserve_all_chronological_combinations():
    adapter = JinAirAdapter(profile_dir=None)
    out = adapter.parse(_capture(OUT))
    incoming = adapter.parse(_capture(IN, inbound=True))

    combinations = sum(
        1
        for out_row in out
        if out_row.amount is not None
        for in_row in incoming
        if in_row.amount is not None and in_row.travel_date > out_row.travel_date
    )
    assert combinations == 15_565


def test_days_absent_from_the_calendar_are_kept_as_null_with_a_reason():
    rows = JinAirAdapter(profile_dir=None).parse(_capture(OUT))
    by_date = {r.travel_date: r for r in rows}

    # 2026-09-09 실제 응답에 없는 날짜. 가격이 없다는 것과 응답에 없었다는 것을
    # 구분할 수 있어야 한다.
    listed = json.loads(OUT.read_bytes())
    absent = sorted(set(by_date) - {next(iter(x)) for x in listed})
    assert absent  # 실측상 구멍이 있다
    for key in by_date:
        row = by_date[key]
        if row.amount is None:
            assert row.extras == {"absent_from_calendar": True}
        else:
            assert row.extras == {}


def test_calendar_missing_window_start_fails_closed():
    payload = json.loads(OUT.read_bytes())
    cap = replace(_capture(OUT), body=json.dumps(payload[30:]).encode())

    with pytest.raises(ParseError, match="요청 창을 덮지 않는다"):
        JinAirAdapter(profile_dir=None).parse(cap)


#: 2026-12-19 실제 ICN->UKB 출국 달력. 180일 창(~2027-06-17) 중
#: 동계 스케줄 마지막 날 2027-03-27에서 끝났다.
SEASON_END = RAW / "jinair_icnukb_rt_20261220_seasonend.json"


def test_real_calendar_ending_before_window_end_keeps_tail_absent():
    cap = replace(
        _capture(SEASON_END),
        captured_at="2026-12-19T17:12:57Z",
        request_url="https://fare.jinair.com/ICNUKB/RT/KOR/KRW/totalamounts.json",
        req_destination="UKB",
        req_date_from="2026-12-20",
        req_date_to="2027-06-17",
    )
    rows = JinAirAdapter(profile_dir=None).parse(cap)
    by_date = {row.travel_date: row for row in rows}

    assert min(by_date) == "2026-12-20"
    assert max(by_date) == "2027-06-17"
    assert len(rows) == 180
    assert by_date["2027-03-27"].amount is not None
    tail = [by_date[d] for d in sorted(by_date) if d > "2027-03-27"]
    assert len(tail) == 82
    assert all(r.amount is None and r.extras == {"absent_from_calendar": True}
               for r in tail)


#: 2026-12-24 04:06 KST 실제 PUS->FUK 출국 달력. 전날(12-23) 항목이 남아 있다.
PAST_DAY = RAW / "jinair_pusfuk_rt_20261224_pastday.json"


def _past_day_capture(date_from: str) -> RawCapture:
    return replace(
        _capture(PAST_DAY),
        captured_at="2026-12-23T19:06:25Z",
        request_url="https://fare.jinair.com/PUSFUK/RT/KOR/KRW/totalamounts.json",
        req_origin="PUS",
        req_destination="FUK",
        req_date_from=date_from,
        req_date_to="2027-06-21",
    )


def test_real_calendar_with_leftover_yesterday_drops_only_that_day():
    rows = JinAirAdapter(profile_dir=None).parse(_past_day_capture("2026-12-24"))
    by_date = {row.travel_date: row.amount for row in rows}

    assert min(by_date) == "2026-12-24"
    assert len(rows) == 180
    assert by_date["2026-12-24"] == 114_600
    assert sum(1 for amount in by_date.values() if amount is not None) == 175


def test_calendar_older_than_yesterday_fails_closed():
    with pytest.raises(ParseError, match="보다 앞이다"):
        JinAirAdapter(profile_dir=None).parse(_past_day_capture("2026-12-25"))


def test_non_integer_in_mutated_real_response_fails_closed():
    payload = json.loads(OUT.read_bytes())
    first_date = next(iter(payload[0]))
    payload[0][first_date] = 76_500.5
    cap = replace(_capture(OUT), body=json.dumps(payload).encode())

    with pytest.raises(NonIntegerAmountError):
        JinAirAdapter(profile_dir=None).parse(cap)


@pytest.mark.parametrize("trip_type,pos", [("OW", "KOR"), ("RT", "JPN")])
def test_out_of_scope_requests_stop_before_browser(trip_type, pos, tmp_path):
    adapter = JinAirAdapter(profile_dir=tmp_path / "unused")
    with pytest.raises(UnsupportedRequest):
        adapter.fetch("ICN", "KIX", trip_type, pos)


class _SavedRoundTrip(JinAirAdapter):
    """네트워크 대신 위의 실제 저장 응답을 넘기는 러너 배선용 어댑터."""

    def offered_routes(self):
        return self.routes()

    def routes(self):
        return [Route("LJ", "ICN", "KIX")]

    def airport_rows(self):
        return [
            {"iata": "ICN", "name": "서울/인천", "country": "KR"},
            {"iata": "KIX", "name": "오사카/간사이", "country": "JP"},
        ]

    def fetch(self, o, d, trip_type, pos):
        return [_capture(OUT), _capture(IN, inbound=True)]


def test_runner_stores_both_real_directional_captures(conn):
    summary = runner.collect(conn, _SavedRoundTrip(profile_dir=None), trip_type="RT", spacing=0)

    assert summary["captures"] == 2
    assert summary["rows"] == 360
    assert conn.execute("SELECT count(*) FROM raw_capture").fetchone()[0] == 2
    snapshots = conn.execute(
        "SELECT origin, destination, n_dates, n_priced FROM route_snapshot "
        "ORDER BY snapshot_id"
    ).fetchall()
    assert [tuple(row) for row in snapshots] == [
        ("ICN", "KIX", 180, 176),
        ("KIX", "ICN", 180, 178),
    ]


# --- 노선 조사 ---------------------------------------------------------------

#: 2026-12-19 공항 선택 레이어에서 읽은 한국 출발지와 출발지별 일본 도착지.
LAYERS = RAW / "jinair_layers_20261220.json"


def test_real_layers_give_korea_japan_routes():
    from ftd.jinair_adapter import offered_from_layers

    layers = json.loads(LAYERS.read_text())
    routes, airports = offered_from_layers(layers["korean"], layers["japan_by_origin"])

    texts = {f"{r.origin}-{r.destination}" for r in routes}
    # 2026-09-11부터 손으로 관리하던 노선표 18개와 같다.
    assert len(routes) == 18
    assert {"ICN-KIX", "ICN-UKB", "PUS-SHI", "PUS-CTS"} <= texts
    assert {r.carrier for r in routes} == {"LJ"}
    assert airports["ICN"]["country"] == "KR" and airports["KIX"]["country"] == "JP"
    assert all(airports[code]["name"] for code in airports)
