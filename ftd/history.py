"""쌓인 관측으로 "어제는 얼마였나"와 "기다리면 어떻게 되나"를 답한다. 읽기 전용.

가격은 화면의 왕복(가는 편 + 오는 편) 총액으로 본다. 날짜는 한국 시각이고, 하루에
여러 번 관측했으면 그날의 마지막 값을 쓴다. 두 구간 중 하나라도 매진이면 매진이다.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
HISTORY_DAYS = 14
#: 이보다 작게 움직인 것은 "그대로"다. 제주항공·진에어는 환율로 매일 몇백 원씩 바뀐다.
MOVE_WON = 10_000
WAIT_DAYS = 3
#: 확률을 낼 때 본보기로 삼는 왕복의 박 수.
SAMPLE_NIGHTS = 3
#: 출발까지 남은 날의 구간(시작, 끝).
BANDS = ((WAIT_DAYS, 14), (15, 60), (61, 9999))
#: 항공사 하나로 확률을 내려면 필요한 표본. 관측일이 며칠뿐이면 그날의 특가에 휘둘린다.
MIN_START_DAYS, MIN_SAMPLES = 5, 300

_SAME_KEY = """y.carrier = o.carrier AND y.origin = o.origin AND y.destination = o.destination
  AND y.travel_date = o.travel_date AND y.trip_type = o.trip_type
  AND y.point_of_sale = o.point_of_sale AND y.currency = o.currency
  AND y.price_kind = o.price_kind"""


def today_kst() -> date:
    return datetime.now(KST).date()


def _midnight(day: date) -> str:
    """한국 시각 ``day`` 0시를 DB의 UTC 문자열로."""
    return (datetime(day.year, day.month, day.day, tzinfo=KST)
            .astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))


def _day(observed_at: str) -> date:
    return datetime.fromisoformat(observed_at).astimezone(KST).date()


def add_yesterday(conn: sqlite3.Connection, rows: list[dict], today: date) -> None:
    """어제가 ``MOVE_WON`` 이상 쌌던 일정에만 ``yesterday_amount``를 붙인다."""
    ids = {i for row in rows for i in row["obs_ids"] if i is not None}
    was = dict(conn.execute(
        f"""
        SELECT o.obs_id, (
            SELECT y.amount FROM price_obs AS y
            WHERE {_SAME_KEY} AND y.observed_at >= ? AND y.observed_at < ?
            ORDER BY y.observed_at DESC, y.obs_id DESC LIMIT 1)
        FROM json_each(?) AS j JOIN price_obs AS o ON o.obs_id = j.value
        """,
        (_midnight(today - timedelta(1)), _midnight(today), json.dumps(sorted(ids))),
    ).fetchall())
    for row in rows:
        amounts = [was.get(i) for i in row["obs_ids"]]
        if all(amounts) and row["total_amount"] - sum(amounts) >= MOVE_WON:
            row["yesterday_amount"] = sum(amounts)


def price_days(conn: sqlite3.Connection, obs_ids: list[int], today: date) -> list[dict]:
    """최근 ``HISTORY_DAYS``일의 날짜별 총액. 매진은 ``None``, 관측이 없는 날은 뺀다."""
    legs = []
    for obs_id in obs_ids:
        legs.append({_day(at): amount for at, amount in conn.execute(
            f"""
            SELECT y.observed_at, y.amount FROM price_obs AS o JOIN price_obs AS y ON {_SAME_KEY}
            WHERE o.obs_id = ? AND y.observed_at >= ? ORDER BY y.observed_at, y.obs_id
            """, (obs_id, _midnight(today - timedelta(HISTORY_DAYS - 1))))})
    days = sorted(set.intersection(*(set(leg) for leg in legs)))
    return [{"day": day.isoformat(),
             "amount": sum(leg[day] for leg in legs) if all(leg[day] for leg in legs) else None}
            for day in days]


# ---------------------------------------------------------------------------
# 3일 뒤 확률. 전체 관측을 훑어 몇 초 걸리므로 웹이 아니라 bin/publish-db가 사본에 적는다.
# ---------------------------------------------------------------------------

_ODDS_DDL = """
CREATE TABLE IF NOT EXISTS wait_odds (
    carrier TEXT NOT NULL,      -- 빈 문자열은 전체 항공사
    days_from INTEGER NOT NULL, days_to INTEGER NOT NULL,
    n INTEGER NOT NULL, start_days INTEGER NOT NULL,
    gone INTEGER NOT NULL, dearer INTEGER NOT NULL, same INTEGER NOT NULL, cheaper INTEGER NOT NULL,
    PRIMARY KEY (carrier, days_from)
)"""
OUTCOMES = ("gone", "dearer", "same", "cheaper")


def _series(rows: Iterable) -> dict[date, dict[date, int | None]]:
    """{여행일: {관측일: 금액}}"""
    found: dict[date, dict[date, int | None]] = defaultdict(dict)
    for travel, at, amount in rows:
        found[date.fromisoformat(travel)][_day(at)] = amount
    return found


def write_odds(conn: sqlite3.Connection) -> int:
    """왕복마다 ``WAIT_DAYS``일 뒤 어떻게 됐는지 세어 ``wait_odds``에 적는다."""
    counts: dict[tuple, dict] = defaultdict(lambda: dict.fromkeys(OUTCOMES, 0))
    starts: dict[tuple, set] = defaultdict(set)
    sql = """SELECT travel_date, observed_at, amount FROM price_obs
        WHERE carrier = ? AND origin = ? AND destination = ? AND trip_type = ?
          AND point_of_sale = 'KOR' AND currency = 'KRW' AND price_kind = 'calendar'
        ORDER BY obs_id"""
    routes = conn.execute("SELECT DISTINCT carrier, origin, destination FROM price_obs "
                          "WHERE trip_type = 'RT_OUT'").fetchall()
    for carrier, origin, destination in routes:
        outs = _series(conn.execute(sql, (carrier, origin, destination, "RT_OUT")))
        backs = _series(conn.execute(sql, (carrier, destination, origin, "RT_IN")))
        for travel, out in outs.items():
            back = backs.get(travel + timedelta(SAMPLE_NIGHTS), {})
            for day in out.keys() & back.keys():
                later, left = day + timedelta(WAIT_DAYS), (travel - day).days
                band = next((b for b in BANDS if b[0] <= left <= b[1]), None)
                if band is None or not (out[day] and back[day]) or not (later in out and later in back):
                    continue
                if not (out[later] and back[later]):
                    outcome = "gone"
                else:
                    move = out[later] + back[later] - out[day] - back[day]
                    outcome = ("cheaper" if move <= -MOVE_WON else
                               "dearer" if move >= MOVE_WON else "same")
                for key in ((carrier, *band), ("", *band)):
                    counts[key][outcome] += 1
                    starts[key].add(day)
    conn.execute(_ODDS_DDL)
    conn.execute("DELETE FROM wait_odds")
    conn.executemany(
        "INSERT INTO wait_odds VALUES (?,?,?,?,?,?,?,?,?)",
        [(*key, sum(c.values()), len(starts[key]), *(c[o] for o in OUTCOMES))
         for key, c in counts.items()])
    conn.commit()
    return len(counts)


def odds(conn: sqlite3.Connection, carrier: str, depart: date, today: date) -> dict | None:
    """합이 100인 정수 백분율. 표본이 모자란 항공사는 전체 항공사 값을 쓴다."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'wait_odds'").fetchone():
        return None
    row = conn.execute(
        """
        SELECT * FROM wait_odds WHERE carrier IN (?, '') AND ? BETWEEN days_from AND days_to
          AND start_days >= ? AND n >= ? ORDER BY carrier = '' LIMIT 1
        """, (carrier, (depart - today).days, MIN_START_DAYS, MIN_SAMPLES)).fetchone()
    if row is None:
        return None
    exact = {o: row[o] * 100 / row["n"] for o in OUTCOMES}
    percent = {o: int(v) for o, v in exact.items()}
    for o in sorted(OUTCOMES, key=lambda o: percent[o] - exact[o])[:100 - sum(percent.values())]:
        percent[o] += 1
    return {**percent, "carrier": row["carrier"] or None,
            "days_from": row["days_from"], "days_to": row["days_to"]}
