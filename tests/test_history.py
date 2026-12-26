"""어제 가격, 가격 흐름, 3일 뒤 확률. 금액은 계산 확인용이고 항공사 응답이 아니다."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest

from ftd import db, history
from ftd.adapter import PriceObs
from ftd.web import create_app
from tests.conftest import bodyless_capture
from tests.test_web import _ASGIClient

TODAY = date(2026, 9, 12)
OUT, BACK = date(2026, 10, 1), date(2026, 10, 4)


def _observe(conn, at, out, back, travel=OUT):
    """왕복 한 건을 관측하고 두 obs_id를 돌려준다."""
    cap = db.insert_raw_capture(conn, "run", replace(bodyless_capture(), captured_at=at))
    db.insert_price_obs(conn, cap, at, "t", [
        PriceObs("LJ", o, d, day.isoformat(), kind, "KOR", "KRW", "calendar", amount)
        for o, d, day, kind, amount in (
            ("ICN", "KIX", travel, "RT_OUT", out),
            ("KIX", "ICN", travel + timedelta(3), "RT_IN", back))])
    last = conn.execute("SELECT max(obs_id) FROM price_obs").fetchone()[0]
    return [last - 1, last]


def _yesterday(conn, ids, total):
    row = {"obs_ids": ids, "total_amount": total}
    history.add_yesterday(conn, [row], TODAY)
    return row.get("yesterday_amount")


def test_yesterday_uses_korean_days_and_the_last_look(conn):
    _observe(conn, "2026-09-10T14:59:59Z", 10_000, 10_000)   # 한국 9/10 밤
    _observe(conn, "2026-09-10T15:00:00Z", 60_000, 60_000)   # 한국 9/11 0시
    _observe(conn, "2026-09-11T10:00:00Z", 70_000, 75_000)   # 9/11 마지막
    ids = _observe(conn, "2026-09-11T19:00:00Z", 80_000, 90_000)  # 9/12 새벽
    assert _yesterday(conn, ids, 170_000) == 145_000


@pytest.mark.parametrize("out, back", [(80_100, 80_000), (99_000, 99_000), (None, 50_000)])
def test_yesterday_is_silent_unless_clearly_cheaper(conn, out, back):
    """1만원 미만 차이, 어제가 비쌌던 것, 어제 매진이던 것은 붙이지 않는다."""
    _observe(conn, "2026-09-10T19:00:00Z", out, back)
    ids = _observe(conn, "2026-09-11T19:00:00Z", 85_000, 85_000)
    assert _yesterday(conn, ids, 170_000) is None


def test_price_days_marks_sold_out_and_skips_old_days(conn):
    _observe(conn, "2026-08-20T19:00:00Z", 1_000, 1_000)
    _observe(conn, "2026-09-09T19:00:00Z", 50_000, 60_000)
    _observe(conn, "2026-09-10T19:00:00Z", None, 60_000)
    ids = _observe(conn, "2026-09-11T19:00:00Z", 70_000, 60_000)
    assert history.price_days(conn, ids, TODAY) == [
        {"day": "2026-09-10", "amount": 110_000}, {"day": "2026-09-11", "amount": None},
        {"day": "2026-09-12", "amount": 130_000}]


def test_odds_count_round_trips_three_days_later(conn, monkeypatch):
    later = [(None, 100_000), (120_000, 100_000), (100_000, 109_999), (100_000, 90_000)]
    for i, (out, back) in enumerate(later):
        travel = OUT + timedelta(i)
        _observe(conn, "2026-09-09T00:00:00Z", 100_000, 100_000, travel)
        _observe(conn, "2026-09-12T00:00:00Z", out, back, travel)
    history.write_odds(conn)
    history.write_odds(conn)  # 다시 적어도 쌓이지 않는다
    assert history.odds(conn, "LJ", OUT, TODAY) is None  # 표본 부족

    monkeypatch.setattr(history, "MIN_START_DAYS", 1)
    monkeypatch.setattr(history, "MIN_SAMPLES", 4)
    got = history.odds(conn, "LJ", OUT, TODAY)
    assert [got[o] for o in history.OUTCOMES] == [25, 25, 25, 25]
    assert got["carrier"] == "LJ"
    assert history.odds(conn, "RF", OUT, TODAY)["carrier"] is None  # 모르는 항공사는 전체 값
    assert history.odds(conn, "LJ", TODAY + timedelta(2), TODAY) is None  # 3일 안에 출발


def test_odds_always_add_up_to_a_hundred(conn, monkeypatch):
    monkeypatch.setattr(history, "MIN_SAMPLES", 1)
    conn.execute(history._ODDS_DDL)
    conn.execute("INSERT INTO wait_odds VALUES ('LJ', 15, 60, 7, 9, 1, 2, 2, 2)")
    got = history.odds(conn, "LJ", OUT, TODAY)
    assert sum(got[o] for o in history.OUTCOMES) == 100


def test_history_api_works_without_the_odds_table(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(history, "today_kst", lambda: TODAY)
    ids = _observe(conn, "2026-09-11T19:00:00Z", 70_000, 60_000)
    client = _ASGIClient(create_app(tmp_path / "t.db"))
    got = client.get(f"/api/history?obs={ids[0]},{ids[1]}").json()
    assert got["days"] == [{"day": "2026-09-12", "amount": 130_000}]
    assert got["odds"] is None
    assert client.get("/api/history?obs=98,99").status_code == 404
    assert client.get("/api/history?obs=1").status_code == 422
