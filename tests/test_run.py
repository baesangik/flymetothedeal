"""run 루프 / DB 오케스트레이션 테스트.

fetch_pair를 대체할 때도 항공편을 지어내지 않는다.
실제 fixture(t2_dates_oneway)에서 파싱한 행을 그대로 쓴다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ftd import collect, db

RAW = Path(__file__).parent / "fixtures" / "raw"
ONEWAY_CAL = RAW / "t2_dates_oneway_001_200.txt"


def _real_rows(origin="ICN", dest="FUK"):
    from fli.search._wire import parse_first_wrb_payload

    payload = parse_first_wrb_payload(ONEWAY_CAL.read_text())
    observed_at = db.utc_now()
    return [
        {"capture_id": None, "observed_at": observed_at, "origin": origin, "dest": dest,
         "dep_date": d, "price": p, "currency": c or "KRW",
         "pos_country": "KR", "trip_type": "ONE_WAY"}
        for d, p, c in collect.parse_calendar(payload)
    ]


def _stub(monkeypatch, results: dict):
    def fake(origin, dest, raw_dir, today=None):
        outcome = results[(origin, dest)]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    monkeypatch.setattr(collect, "fetch_pair", fake)


def _ok_result(origin, dest):
    rows = _real_rows(origin, dest)
    return collect.CaptureResult(
        origin=origin, dest=dest, status="OK", rows=rows, n_rows=len(rows),
        n_priced=sum(1 for r in rows if r["price"] is not None), n_dropped_airport=0,
        http_status=200, raw_path="/dev/null", raw_bytes=9505,
        wire_origin=origin, wire_dest=dest,
    )


def test_run_writes_capture_and_observations(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "ROOT", tmp_path)
    _stub(monkeypatch, {("ICN", "FUK"): _ok_result("ICN", "FUK")})
    s = collect.run(tmp_path / "t.db", pairs=[("ICN", "FUK")], spacing=0)

    assert s["ok"] == 1 and s["empty"] == 0 and s["error"] == 0
    assert s["obs"] == 60

    conn = db.connect(tmp_path / "t.db")
    cap = conn.execute("SELECT * FROM capture").fetchone()
    assert cap["status"] == "OK"
    assert cap["finished_at"] is not None
    assert cap["req_origin"] == "ICN" and cap["wire_origin"] == "ICN"
    assert cap["horizon_days"] == 60
    assert cap["currency"] == "KRW" and cap["pos_country"] == "KR"
    assert cap["n_rows"] == 60 and cap["n_priced"] == 60
    assert cap["n_dropped_airport"] == 0
    # req_from_date와 dep_date는 다른 것이다
    dep_dates = [r[0] for r in conn.execute("SELECT dep_date FROM price_obs")]
    assert cap["req_from_date"] not in (None, "")
    assert len(set(dep_dates)) == 60


def test_empty_is_recorded_not_raised(monkeypatch, tmp_path):
    """0행 + 파싱성공 -> EMPTY. raise 하지 않는다."""
    monkeypatch.setattr(db, "ROOT", tmp_path)
    empty = collect.CaptureResult(origin="ICN", dest="TAK", status="EMPTY", rows=[],
                                  n_rows=0, n_priced=0, n_dropped_airport=0,
                                  http_status=200, wire_origin="ICN", wire_dest="TAK")
    _stub(monkeypatch, {("ICN", "TAK"): empty})
    s = collect.run(tmp_path / "t.db", pairs=[("ICN", "TAK")], spacing=0)

    assert s["empty"] == 1 and s["error"] == 0 and s["obs"] == 0
    conn = db.connect(tmp_path / "t.db")
    assert conn.execute("SELECT status FROM capture").fetchone()[0] == "EMPTY"


def test_wire_mismatch_is_fail_closed(monkeypatch, tmp_path):
    """req != wire는 죽는다. capture는 ERROR로 남는다."""
    monkeypatch.setattr(db, "ROOT", tmp_path)
    _stub(monkeypatch, {("ICN", "OKA"): collect.WireMismatchError("ICN->NAH")})
    with pytest.raises(collect.WireMismatchError):
        collect.run(tmp_path / "t.db", pairs=[("ICN", "OKA")], spacing=0)

    conn = db.connect(tmp_path / "t.db")
    cap = conn.execute("SELECT status, error FROM capture").fetchone()
    assert cap["status"] == "ERROR"
    assert "NAH" in cap["error"]


def test_parse_failure_is_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "ROOT", tmp_path)
    _stub(monkeypatch, {("ICN", "FUK"): collect.ParseFailure("응답 구조 변화")})
    with pytest.raises(collect.ParseFailure):
        collect.run(tmp_path / "t.db", pairs=[("ICN", "FUK")], spacing=0)


def test_stale_capture_becomes_abandoned(monkeypatch, tmp_path):
    """이전 run의 미완 capture는 ABANDONED로 마감된다."""
    monkeypatch.setattr(db, "ROOT", tmp_path)
    dbf = tmp_path / "t.db"
    conn = db.connect(dbf)
    db.open_capture(conn, run_id="old-run", req_origin="ICN", req_dest="FUK",
                    req_from_date="2026-09-07", req_to_date="2026-11-05", horizon_days=60,
                    trip_type="ONE_WAY", currency="KRW", pos_country="KR",
                    pos_language="en", endpoint="GetCalendarGraph", fli_version="0.9.0")
    conn.close()

    _stub(monkeypatch, {("ICN", "FUK"): _ok_result("ICN", "FUK")})
    s = collect.run(dbf, pairs=[("ICN", "FUK")], spacing=0)
    assert s["abandoned"] == 1

    conn = db.connect(dbf)
    old = conn.execute("SELECT status, finished_at FROM capture WHERE run_id='old-run'").fetchone()
    assert old["status"] == "ABANDONED"
    assert old["finished_at"] is not None
    # append-only: 그 capture의 price_obs는 지우지 않는다
    assert conn.execute("SELECT COUNT(*) FROM price_obs").fetchone()[0] == 60


def test_rate_limit_aborts_run(monkeypatch, tmp_path):
    """연속 429는 남은 쌍을 포기하고 멈춘다. 계속 때리지 않는다."""
    monkeypatch.setattr(db, "ROOT", tmp_path)
    pairs = [("ICN", f"X{i}") for i in range(10)]
    _stub(monkeypatch, {p: collect.RateLimited(f"{p[0]}->{p[1]}: HTTP 429") for p in pairs})
    s = collect.run(tmp_path / "t.db", pairs=pairs, spacing=0)

    assert s["error"] == collect.MAX_CONSECUTIVE_429
    assert s["ok"] == 0
    conn = db.connect(tmp_path / "t.db")
    n = conn.execute("SELECT COUNT(*) FROM capture WHERE status='ERROR'").fetchone()[0]
    assert n == collect.MAX_CONSECUTIVE_429, "429인데 전체 쌍을 다 때렸다"


def test_single_writer_lock(tmp_path):
    lock = tmp_path / "l.lock"
    with db.SingleWriterLock(lock):
        with pytest.raises(db.AlreadyRunning):
            with db.SingleWriterLock(lock):
                pass


def test_price_obs_append_only_enforced(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    cid = db.open_capture(conn, run_id="r", req_origin="ICN", req_dest="FUK",
                          req_from_date="2026-09-07", req_to_date="2026-11-05",
                          horizon_days=60, trip_type="ONE_WAY", currency="KRW",
                          pos_country="KR", pos_language="en",
                          endpoint="GetCalendarGraph", fli_version="0.9.0")
    rows = _real_rows()
    for r in rows:
        r["capture_id"] = cid
    db.insert_observations(conn, rows[:5])
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE price_obs SET price = 1")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM price_obs")


def test_null_price_stored_as_null(tmp_path):
    """price=None이 NULL로 저장되고 n_priced가 맞게 세어진다."""
    conn = db.connect(tmp_path / "t.db")
    cid = db.open_capture(conn, run_id="r", req_origin="ICN", req_dest="FUK",
                          req_from_date="2026-09-07", req_to_date="2026-11-05",
                          horizon_days=60, trip_type="ONE_WAY", currency="KRW",
                          pos_country="KR", pos_language="en",
                          endpoint="GetCalendarGraph", fli_version="0.9.0")
    rows = _real_rows()[:3]
    rows[1]["price"] = None          # 실제 행의 가격 필드만 비운다
    for r in rows:
        r["capture_id"] = cid
    db.insert_observations(conn, rows)
    got = conn.execute("SELECT price FROM price_obs ORDER BY obs_id").fetchall()
    assert [g[0] for g in got][1] is None
    assert conn.execute("SELECT COUNT(*) FROM price_obs WHERE price IS NULL").fetchone()[0] == 1


def test_rotate_pairs_cycles_starvation():
    """429로 끊길 때 굶는 쌍이 날마다 바뀐다."""
    from datetime import date

    pairs = [("A", str(i)) for i in range(5)]
    r1 = collect.rotate_pairs(pairs, date(2026, 9, 6))
    r2 = collect.rotate_pairs(pairs, date(2026, 9, 7))
    assert sorted(r1) == sorted(pairs), "쌍이 유실되면 안 된다"
    assert len(r1) == len(pairs)
    assert r1 != r2, "날마다 시작점이 달라야 한다"
    # 같은 날은 재현 가능
    assert collect.rotate_pairs(pairs, date(2026, 9, 6)) == r1
    # 5일이면 모든 시작점을 순회한다
    starts = {collect.rotate_pairs(pairs, date(2026, 9, 6 + d))[0] for d in range(5)}
    assert len(starts) == 5


def test_run_rotate_can_be_disabled(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "ROOT", tmp_path)
    _stub(monkeypatch, {("ICN", "FUK"): _ok_result("ICN", "FUK")})
    s = collect.run(tmp_path / "t.db", pairs=[("ICN", "FUK")], spacing=0, rotate=False)
    assert s["ok"] == 1
