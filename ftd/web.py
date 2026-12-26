"""저장된 항공권 가격을 조회하는 읽기 전용 FastAPI 앱."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse

from ftd import bag, db, flightcheck, history, itinerary, rail, trip

INDEX_HTML = Path(__file__).with_name("fly.html")
CLASSIC_HTML = Path(__file__).with_name("web.html")
ROUTE_HTML = Path(__file__).with_name("route.html")

CARRIER_NAMES = {
    "LJ": "진에어",
    "7C": "제주항공",
    "TW": "트리니티항공",
    "ZE": "이스타항공",
    "MM": "피치항공",
    "BX": "에어부산",
    "ZG": "집에어",
    "RF": "에어로케이",
}

# 다구간은 도시 짝이 수백 개라 출발일을 전부 실으면 응답이 수 MB가 된다. 짝마다 이만큼만
# 싣고, 나머지 날짜는 달력에서 날을 골랐을 때(touch) 준다.
OPEN_JAW_PER_ROUTE = 20

# `airport` 테이블은 항공사 응답으로만 채운다(db.upsert_airports). 이스타항공의
# 노선 API(departureRoute/arrivalRoute)는 stationCode만 주고 이름 필드가 없어서
# TKS 같은 공항은 이름 없이 저장된다. 여기 표시용 보조 매핑은 DB나 수집 규칙을
# 건드리지 않고 화면 표시에서만 빈 이름을 보완한다.
AIRPORT_NAME_FALLBACK = {
    "TKS": "도쿠시마",
}


# 구글 공개 캘린더의 공휴일 판(기념일 제외). 대체·임시공휴일까지 들어 있고 키가 필요 없다.
HOLIDAY_ICS = {
    "KR": "https://calendar.google.com/calendar/ical/ko.south_korea.official%23holiday%40group.v.calendar.google.com/public/basic.ics",
    "JP": "https://calendar.google.com/calendar/ical/ko.japanese.official%23holiday%40group.v.calendar.google.com/public/basic.ics",
}
HOLIDAY_TTL_S = 86400
HOLIDAY_RETRY_S = 600
RATE_TTL_S = 86400
RATE_RETRY_S = 600
# 일본 캘린더는 한국어판도 이름이 영어로 온다. 모르는 이름은 온 그대로 보여 준다.
JP_HOLIDAY_NAMES = {
    "New Year's Day": "설날", "Coming of Age Day": "성인의 날", "National Foundation Day": "건국기념일",
    "Emperor's Birthday": "일왕 생일", "Spring Equinox": "춘분", "Shōwa Day": "쇼와의 날",
    "Constitution Memorial Day": "헌법기념일", "Greenery Day": "녹색의 날", "Children's Day": "어린이날",
    "Sea Day": "바다의 날", "Mountain Day": "산의 날", "Respect for the Aged Day": "경로의 날",
    "Autumn Equinox": "추분", "Sports Day": "스포츠의 날", "Culture Day": "문화의 날",
    "Labor Thanksgiving Day": "근로감사의 날", "Bridge Public holiday": "국민의 휴일",
}


def parse_holidays(ics: str) -> dict[str, str]:
    """공휴일 iCalendar를 {날짜: 이름}으로 바꾼다. 한 건도 없으면 응답이 바뀐 것으로 본다."""
    found: dict[str, str] = {}
    for event in ics.replace("\r\n", "\n").replace("\n ", "").split("BEGIN:VEVENT")[1:]:
        fields = dict(line.split(":", 1) for line in event.splitlines() if ":" in line)
        day = date.fromisoformat(fields["DTSTART;VALUE=DATE"]).isoformat()
        name = fields["SUMMARY"].replace("\\,", ",")
        base = name.removeprefix("쉬는 날 ").removeprefix("Day off for ").removesuffix(" observed")
        name = JP_HOLIDAY_NAMES.get(base, base) + (" 대체휴일" if base != name else "")
        found[day] = f"{found[day]}·{name}" if day in found else name
    if not found:
        raise ValueError("공휴일 캘린더에 일정이 없습니다.")
    return dict(sorted(found.items()))


def _fetch_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.read().decode("utf-8")


def _readonly_connection(db_path: Path) -> sqlite3.Connection:
    """웹 조회가 수집 DB를 만들거나 수정하지 않도록 읽기 전용으로 연다."""
    if not db_path.is_file():
        raise FileNotFoundError(db_path)
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _json_value(value: str | None) -> Any:
    if value is None:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        # DB CHECK가 JSON을 강제하지만, 구 DB도 조회할 수 있게 원문을 보존한다.
        return value


def _airport(row: sqlite3.Row | None, fallback: str) -> dict[str, Any]:
    if row is None:
        return {
            "iata": fallback,
            "name": AIRPORT_NAME_FALLBACK.get(fallback),
            "country": None,
            "region": None,
            "tz": None,
        }
    return {
        "iata": row["iata"],
        "name": row["name"] or AIRPORT_NAME_FALLBACK.get(row["iata"]),
        "country": row["country"],
        "region": row["region"],
        "tz": row["tz"],
    }


def city_name(name: str | None) -> str | None:
    """공항 이름에서 도시만 남긴다. 최저가탐색 화면은 공항을 구분하지 않는다.

    이름은 마지막에 수집한 항공사의 표기로 바뀌므로 `도쿄/나리타`, `도쿄(나리타)`,
    `도쿄 (나리타)`를 모두 받는다.
    """
    return re.split(r"[/(（]", name)[0].strip() or name if name else None


def _observation(row: sqlite3.Row) -> dict[str, Any]:
    """가격 행과 그 근거 capture의 조회 가능한 정보를 모두 직렬화한다."""
    return {
        "source": "collected",
        "obs_id": row["obs_id"],
        "capture_id": row["capture_id"],
        "observed_at": row["observed_at"],
        "parsed_at": row["parsed_at"],
        "parser_version": row["parser_version"],
        "carrier": row["carrier"],
        "carrier_name": CARRIER_NAMES.get(row["carrier"]),
        "origin": row["origin"],
        "destination": row["destination"],
        "travel_date": row["travel_date"],
        "trip_type": row["trip_type"],
        "point_of_sale": row["point_of_sale"],
        "currency": row["currency"],
        "price_kind": row["price_kind"],
        "amount": row["amount"],
        "pair_date": row["pair_date"],
        "itinerary_key": row["itinerary_key"],
        "extras": _json_value(row["extras"]),
        "capture": {
            "run_id": row["run_id"],
            "endpoint": row["endpoint"],
            "captured_at": row["capture_captured_at"],
            "request_url": row["request_url"],
            "request_method": row["request_method"],
            "request_origin": row["req_origin"],
            "request_destination": row["req_destination"],
            "request_trip_type": row["req_trip_type"],
            "request_point_of_sale": row["req_pos"],
            "request_currency": row["req_currency"],
            "request_date_from": row["req_date_from"],
            "request_date_to": row["req_date_to"],
            "http_status": row["http_status"],
            "content_type": row["content_type"],
            "body_bytes": row["body_bytes"],
            "body_sha256": row["body_sha256"],
        },
    }


_OBSERVATION_SQL = """
SELECT
    p.*,
    c.run_id,
    c.endpoint,
    c.captured_at AS capture_captured_at,
    c.request_url,
    c.request_method,
    c.req_origin,
    c.req_destination,
    c.req_trip_type,
    c.req_pos,
    c.req_currency,
    c.req_date_from,
    c.req_date_to,
    c.http_status,
    c.content_type,
    c.body_bytes,
    c.body_sha256
FROM price_obs_on_sale AS p
JOIN raw_capture AS c ON c.capture_id = p.capture_id
WHERE p.origin = ? AND p.destination = ?
  AND (? IS NULL OR p.travel_date >= ?)
  AND (? IS NULL OR p.travel_date <= ?)
ORDER BY p.travel_date, p.amount IS NULL, p.amount, p.carrier, p.price_kind
LIMIT ?
"""


def _search_direction(
    conn: sqlite3.Connection,
    origin: str,
    destination: str,
    date_from: date | None,
    date_to: date | None,
    limit: int,
) -> list[dict[str, Any]]:
    start = date_from.isoformat() if date_from else None
    end = date_to.isoformat() if date_to else None
    rows = conn.execute(
        _OBSERVATION_SQL,
        (origin, destination, start, start, end, end, limit),
    )
    return [_observation(row) for row in rows]


def _manual_fares(
    conn: sqlite3.Connection,
    origin: str,
    destination: str,
    date_from: date | None,
    date_to: date | None,
    limit: int,
) -> list[dict[str, Any]]:
    start = date_from.isoformat() if date_from else None
    end = date_to.isoformat() if date_to else None
    rows = conn.execute(
        """
        SELECT * FROM fare_override_live
        WHERE origin = ? AND destination = ?
          AND (? IS NULL OR travel_date >= ?)
          AND (? IS NULL OR travel_date <= ?)
        ORDER BY travel_date, amount IS NULL, amount, carrier
        LIMIT ?
        """,
        (origin, destination, start, start, end, end, limit),
    )
    return [
        {
            "source": "manual",
            "override_id": row["override_id"],
            "created_at": row["created_at"],
            "source_name": row["source"],
            "note": row["note"],
            "carrier": row["carrier"],
            "carrier_name": CARRIER_NAMES.get(row["carrier"]),
            "origin": row["origin"],
            "destination": row["destination"],
            "travel_date": row["travel_date"],
            "trip_type": row["trip_type"],
            "point_of_sale": row["point_of_sale"],
            "currency": row["currency"],
            "price_kind": row["price_kind"],
            "amount": row["amount"],
            "pair_date": row["pair_date"],
            "valid_from": row["valid_from"],
            "valid_to": row["valid_to"],
        }
        for row in rows
    ]


def _segment(
    conn: sqlite3.Connection,
    origin: str,
    destination: str,
    date_from: date | None,
    date_to: date | None,
    limit: int,
) -> dict[str, Any]:
    observations = _search_direction(conn, origin, destination, date_from, date_to, limit)
    manual = _manual_fares(conn, origin, destination, date_from, date_to, limit)
    prices = [row["amount"] for row in observations + manual if row["amount"] is not None]
    currencies = sorted({row["currency"] for row in observations + manual})
    return {
        "origin": origin,
        "destination": destination,
        "observations": observations,
        "manual_fares": manual,
        "count": len(observations) + len(manual),
        "lowest_amount": min(prices) if prices and len(currencies) == 1 else None,
        "currency": currencies[0] if len(currencies) == 1 else None,
        "currencies": currencies,
    }


def _journey_leg(fare: itinerary.Fare) -> dict[str, Any]:
    """여정 구간 1개. 어느 관측에서 나온 금액인지까지 함께 돌려준다."""
    return {
        "carrier": fare.carrier,
        "carrier_name": CARRIER_NAMES.get(fare.carrier),
        "origin": fare.origin,
        "destination": fare.destination,
        "travel_date": fare.travel_date.isoformat(),
        "amount": fare.amount,
        "currency": fare.currency,
        "point_of_sale": fare.point_of_sale,
        "trip_type": fare.trip_type,
        "price_kind": fare.price_kind,
        "source": fare.source,
        "obs_id": fare.obs_id,
        "override_id": fare.override_id,
        "observed_at": fare.observed_at,
    }


def _journey(journey: itinerary.Journey) -> dict[str, Any]:
    return {
        "carrier": journey.carrier,
        "carrier_name": CARRIER_NAMES.get(journey.carrier),
        "total_amount": journey.total_amount,
        "currency": journey.currency,
        "depart_date": journey.depart_date.isoformat(),
        "last_date": journey.last_date.isoformat(),
        "duration_days": journey.duration_days,
        "nights": list(journey.nights),
        "stops": list(journey.stops),
        "legs": [_journey_leg(fare) for fare in journey.fares],
    }


def _legend_journey(value: itinerary.LegendJourney) -> dict[str, Any]:
    """가상 국내 이동과 근거가 있는 항공 구간을 한 동선으로 직렬화한다."""
    fares = iter(value.air_journey.fares)
    steps: list[dict[str, Any]] = []
    for step in value.path.steps:
        if step.mode == "flight":
            steps.append({"mode": "flight", **_journey_leg(next(fares))})
        else:
            steps.append({
                "mode": "ground",
                "origin": step.origin,
                "destination": step.destination,
                "country": step.country,
                "amount": None,
                "duration_days": None,
            })
    return {
        "carrier": value.carrier,
        "carrier_name": CARRIER_NAMES.get(value.carrier),
        "total_amount": value.total_amount,
        "currency": value.currency,
        "depart_date": value.depart_date.isoformat(),
        "last_date": value.last_date.isoformat(),
        "duration_days": value.duration_days,
        "route": list(value.path.points),
        "visits": list(value.path.visits),
        "unique_visit_count": value.path.unique_visit_count,
        "returns_to_first_visit": value.path.returns_to_first_visit,
        "steps": steps,
        "flight_legs": [_journey_leg(fare) for fare in value.air_journey.fares],
    }


def _codes(value: str | None) -> list[str]:
    return [part.strip().upper() for part in (value or "").split(",") if part.strip()]


def _normalize_iata(value: str, field: str) -> str:
    code = value.strip().upper()
    if len(code) != 3 or not code.isascii() or not code.isalpha():
        raise HTTPException(status_code=422, detail=f"{field}은 3자리 IATA 코드여야 합니다.")
    return code


def _normalize_iata_list(value: str, field: str) -> list[str]:
    """쉼표로 여러 공항을 받는 필터(출발/도착 중복선택)를 검증하며 펼친다."""
    codes = list(dict.fromkeys(_codes(value)))
    if not codes:
        raise HTTPException(status_code=422, detail=f"{field}을 하나 이상 선택하세요.")
    return [_normalize_iata(code, field) for code in codes]


def _normalize_optional_iata_list(value: str | None, field: str) -> list[str]:
    return [
        _normalize_iata(code, field)
        for code in list(dict.fromkeys(_codes(value)))
    ]


def _stop_candidates(value: str) -> list[list[str]]:
    """``ICN,KIX|ITM,ICN`` 같은 구간별 후보 문자열을 위치별 후보 리스트로 나눈다.

    쉼표는 구간 순서를, 구간 안의 ``|``는 그 구간에서 허용할 후보 공항이
    여럿(경유지 중복선택)임을 뜻한다.
    """
    groups: list[list[str]] = []
    for token in value.split(","):
        token = token.strip()
        if not token:
            continue
        codes = [code.strip().upper() for code in token.split("|") if code.strip()]
        if codes:
            groups.append(codes)
    return groups


def check_bags(people: int, bags: int) -> None:
    if bags > people:
        raise HTTPException(status_code=422, detail="bags는 people보다 클 수 없습니다.")


def air_amounts(journey: itinerary.Journey, bags: int) -> dict[str, Any]:
    """항공권만의 금액. 고를 때 얹은 수하물 몫은 빼서 ``bag_amount``로 가른다."""
    amounts = [fare.amount - fare.bag_amount for fare in journey.fares]
    share = sum(fare.bag_amount for fare in journey.fares)
    return {"total_amount": sum(amounts), "amounts": amounts,
            **({"bag_amount": share} if bags else {})}


def create_app(db_path: Path | str = db.DEFAULT_DB) -> FastAPI:
    """테스트에서는 임시 DB를 주입하고, 실행 시에는 data/ftd.db를 읽는다."""
    app = FastAPI(
        title="flymetothedeal 가격 조회",
        description="수집된 최신 항공권 가격을 읽기 전용으로 조회합니다.",
        version="0.1.0",
    )
    app.state.db_path = Path(db_path)
    app.state.holidays = {}  # 나라 → (다시 받을 시각, {날짜: 이름})
    app.state.rate = (0.0, rail.fallback_rate())  # (다시 받을 시각, 엔 환율)
    app.state.checker = flightcheck.Checker()

    def current_rate() -> rail.Rate:
        """엔 환율. 하루 한 번 받고, 실패하면 가진 값을 그대로 쓴다."""
        now, (due, rate) = time.monotonic(), app.state.rate
        if now < due:
            return rate
        try:
            app.state.rate = (now + RATE_TTL_S, rail.parse_rate(_fetch_text(rail.RATE_URL)))
        except (OSError, ValueError) as exc:
            print(f"엔 환율을 받지 못했습니다: {exc!r}", file=sys.stderr)
            app.state.rate = (now + RATE_RETRY_S, rate)
        return app.state.rate[1]

    def add_yesterday(rows: list[dict[str, Any]]) -> None:
        """어제가 더 쌌던 일정에 어제 가격을 붙인다. 덤이라 못 읽으면 빠지기만 한다."""
        try:
            with closing(_readonly_connection(app.state.db_path)) as conn:
                history.add_yesterday(conn, rows, history.today_kst())
        except (FileNotFoundError, sqlite3.Error) as exc:
            print(f"어제 가격을 읽지 못했습니다: {exc!r}", file=sys.stderr)

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def index() -> str:
        return INDEX_HTML.read_text(encoding="utf-8")

    @app.get("/classic", response_class=HTMLResponse, include_in_schema=False)
    async def classic() -> str:
        return CLASSIC_HTML.read_text(encoding="utf-8")

    @app.get("/route", response_class=HTMLResponse, include_in_schema=False)
    async def route() -> str:
        """여행 동선 추천 시제품. 첫 화면과 섞지 않고 주소로만 연다."""
        return ROUTE_HTML.read_text(encoding="utf-8")

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        try:
            with closing(_readonly_connection(app.state.db_path)) as conn:
                price_count = conn.execute("SELECT count(*) FROM price_obs_on_sale").fetchone()[0]
                airport_count = conn.execute("SELECT count(*) FROM airport").fetchone()[0]
        except (FileNotFoundError, sqlite3.Error) as exc:
            return {"ok": False, "database": str(app.state.db_path), "detail": str(exc)}
        return {
            "ok": True,
            "database": str(app.state.db_path),
            "price_count": price_count,
            "airport_count": airport_count,
        }

    @app.get("/api/holidays")
    def holidays() -> dict[str, dict[str, str]]:
        """한국·일본 공휴일. 하루 한 번 받고, 실패하면 가진 것을 그대로 쓴다(없으면 빈 값)."""
        now, cache = time.monotonic(), app.state.holidays
        for country, url in HOLIDAY_ICS.items():
            due, days = cache.get(country, (now, {}))
            if now < due:
                continue
            try:
                cache[country] = (now + HOLIDAY_TTL_S, parse_holidays(_fetch_text(url)))
            except (OSError, ValueError, KeyError) as exc:
                print(f"공휴일({country})을 받지 못했습니다: {exc!r}", file=sys.stderr)
                cache[country] = (now + HOLIDAY_RETRY_S, days)
        return {country: cache[country][1] for country in HOLIDAY_ICS}

    @app.get("/api/airports")
    async def airports() -> dict[str, Any]:
        try:
            with closing(_readonly_connection(app.state.db_path)) as conn:
                rows = conn.execute(
                    """
                    SELECT a.*, count(DISTINCT p.obs_id) AS price_count
                    FROM airport AS a
                    LEFT JOIN price_obs_on_sale AS p
                      ON p.origin = a.iata OR p.destination = a.iata
                    GROUP BY a.iata
                    ORDER BY a.country, a.name, a.iata
                    """
                ).fetchall()
                routes = conn.execute(
                    """
                    SELECT origin, destination FROM price_obs_on_sale
                    UNION
                    SELECT origin, destination FROM fare_override_live
                    ORDER BY origin, destination
                    """
                ).fetchall()
                carriers = conn.execute(
                    """
                    SELECT carrier, count(*) AS price_count FROM price_obs_on_sale
                    GROUP BY carrier ORDER BY carrier
                    """
                ).fetchall()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail="가격 DB가 아직 없습니다.") from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=f"가격 DB를 읽을 수 없습니다: {exc}") from exc
        return {
            "airports": [
                {**(airport := _airport(row, row["iata"])),
                 "city": city_name(airport["name"]), "price_count": row["price_count"]}
                for row in rows
            ],
            "routes": [
                {"origin": row["origin"], "destination": row["destination"]}
                for row in routes
            ],
            "carriers": [
                {
                    "carrier": row["carrier"],
                    "carrier_name": CARRIER_NAMES.get(row["carrier"]),
                    "price_count": row["price_count"],
                }
                for row in carriers
            ],
        }

    @app.get("/api/prices")
    async def prices(
        origin: Annotated[
            str, Query(description="출발 공항 IATA 코드. 쉼표로 여러 개를 줄 수 있다.")
        ],
        destination: Annotated[
            str, Query(description="도착 공항 IATA 코드. 쉼표로 여러 개를 줄 수 있다.")
        ],
        date_from: Annotated[date | None, Query(description="여행일 시작")] = None,
        date_to: Annotated[date | None, Query(description="여행일 끝")] = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 500,
    ) -> dict[str, Any]:
        origins = _normalize_iata_list(origin, "origin")
        destinations = _normalize_iata_list(destination, "destination")
        pairs = list(dict.fromkeys(
            (o, d) for o in origins for d in destinations if o != d
        ))
        if not pairs:
            raise HTTPException(status_code=422, detail="출발지와 도착지는 달라야 합니다.")
        if date_from and date_to and date_from > date_to:
            raise HTTPException(status_code=422, detail="시작일은 종료일보다 늦을 수 없습니다.")

        all_codes = tuple(dict.fromkeys(origins + destinations))
        try:
            with closing(_readonly_connection(app.state.db_path)) as conn:
                airport_rows = {
                    row["iata"]: row
                    for row in conn.execute(
                        "SELECT * FROM airport WHERE iata IN "
                        f"({', '.join('?' for _ in all_codes)})",
                        all_codes,
                    )
                }
                routes = []
                for o, d in pairs:
                    outbound = _segment(conn, o, d, date_from, date_to, limit)
                    inbound = _segment(conn, d, o, date_from, date_to, limit)
                    latest_observed_at = conn.execute(
                        """
                        SELECT max(observed_at) FROM price_obs_on_sale
                        WHERE (origin = ? AND destination = ?)
                           OR (origin = ? AND destination = ?)
                        """,
                        (o, d, d, o),
                    ).fetchone()[0]
                    routes.append({
                        "origin": _airport(airport_rows.get(o), o),
                        "destination": _airport(airport_rows.get(d), d),
                        "outbound": outbound,
                        "return": inbound,
                        "latest_observed_at": latest_observed_at,
                    })
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail="가격 DB가 아직 없습니다.") from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=f"가격 DB를 읽을 수 없습니다: {exc}") from exc

        def _sort_key(route: dict[str, Any]) -> tuple[int, int]:
            amounts = [
                a for a in (route["outbound"]["lowest_amount"], route["return"]["lowest_amount"])
                if a is not None
            ]
            return (0 if amounts else 1, sum(amounts) if amounts else 0)

        routes.sort(key=_sort_key)
        observed = [route["latest_observed_at"] for route in routes if route["latest_observed_at"]]

        return {
            "routes": routes,
            "filters": {
                "date_from": date_from.isoformat() if date_from else None,
                "date_to": date_to.isoformat() if date_to else None,
                "limit_per_direction": limit,
            },
            "latest_observed_at": max(observed) if observed else None,
            "limitations": {
                "flight_number": "현재 수집하지 않음",
                "departure_time": "현재 수집하지 않음",
                "arrival_time": "현재 수집하지 않음",
            },
        }

    @app.get("/api/itinerary")
    async def journeys(
        stops: Annotated[
            str,
            Query(
                description=(
                    "경유 순서대로 쉼표로 구분한 IATA 코드. 한 구간에서 여러 후보 공항을 "
                    "허용하려면(경유지 중복선택) 그 위치를 |로 구분한다. "
                    "예: ICN,KIX|ITM,ICN"
                )
            ),
        ],
        date_from: Annotated[date | None, Query(description="여행일 시작")] = None,
        date_to: Annotated[date | None, Query(description="여행일 끝")] = None,
        min_nights: Annotated[int, Query(ge=0, le=365, description="구간 사이 최소 체류일")] = 0,
        max_nights: Annotated[
            int | None, Query(ge=0, le=365, description="구간 사이 최대 체류일")
        ] = None,
        carriers: Annotated[str | None, Query(description="쉼표로 구분한 항공사 코드")] = None,
        price_kinds: Annotated[
            str | None, Query(description=f"쉼표로 구분. 허용: {','.join(itinerary.PRICE_KINDS)}")
        ] = None,
        currency: Annotated[str, Query(min_length=3, max_length=3)] = itinerary.DEFAULT_CURRENCY,
        point_of_sale: Annotated[str, Query()] = itinerary.DEFAULT_POINT_OF_SALE,
        max_total: Annotated[int | None, Query(gt=0, description="총액 상한")] = None,
        sort: Annotated[str, Query(description=f"허용: {','.join(itinerary.SORTS)}")] = "price",
        limit: Annotated[int, Query(ge=1, le=itinerary.MAX_LIMIT)] = itinerary.DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """다구간 여정을 총액이 싼 순으로 조합한다.

        규칙은 두 개다. 다음 구간은 앞 구간보다 먼저 출발할 수 없고, 한 여정은
        한 항공사로만 만든다(편도 관측이 아직 없어 구간 가격이 왕복 구성가격이다).
        구간 위치 하나에 후보 공항이 여러 개면(경유지 중복선택) 각 조합을 구체
        경로로 펼쳐 따로 조합한 뒤 총액 기준으로 합친다.
        """
        selected = _codes(carriers)
        kinds = tuple(_codes(price_kinds) or ())
        candidates = _stop_candidates(stops)
        try:
            stop_paths = itinerary.expand_stops(candidates)
            queries = [
                itinerary.JourneyQuery.from_stops(
                    path,
                    date_from=date_from,
                    date_to=date_to,
                    min_nights=min_nights,
                    max_nights=max_nights,
                    carriers=frozenset(selected) if selected else None,
                    currency=currency.upper(),
                    point_of_sale=point_of_sale.upper(),
                    price_kinds=tuple(kind.lower() for kind in kinds) or itinerary.PRICE_KINDS,
                    max_total=max_total,
                    sort=sort,
                    limit=limit,
                )
                for path in stop_paths
            ]
        except itinerary.QueryError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        all_codes = tuple(dict.fromkeys(code for group in candidates for code in group))
        try:
            with closing(_readonly_connection(app.state.db_path)) as conn:
                fares_by_path = [itinerary.load_fares(conn, query) for query in queries]
                airport_rows = {
                    row["iata"]: row
                    for row in conn.execute(
                        "SELECT * FROM airport WHERE iata IN "
                        f"({', '.join('?' for _ in all_codes)})",
                        all_codes,
                    )
                }
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail="가격 DB가 아직 없습니다.") from exc
        except sqlite3.Error as exc:
            raise HTTPException(
                status_code=503, detail=f"가격 DB를 읽을 수 없습니다: {exc}"
            ) from exc

        results = [
            itinerary.search(path_fares, query)
            for path_fares, query in zip(fares_by_path, queries)
        ]
        result = (
            results[0] if len(results) == 1
            else itinerary.merge_searches(results, sort=sort, limit=limit)
        )
        fares = [fare for group in fares_by_path for fare in group]
        observed = [fare.observed_at for fare in fares if fare.observed_at]
        single = queries[0] if len(queries) == 1 else None
        return {
            "query": {
                "stop_candidates": candidates,
                "stop_combinations": [list(path) for path in stop_paths],
                "stops": list(single.stops) if single else None,
                "legs": [
                    {
                        "origin": leg.origin,
                        "destination": leg.destination,
                        "date_from": leg.date_from.isoformat() if leg.date_from else None,
                        "date_to": leg.date_to.isoformat() if leg.date_to else None,
                        "min_nights_before": leg.min_nights_before,
                        "max_nights_before": leg.max_nights_before,
                    }
                    for leg in single.legs
                ] if single else None,
                "carriers": sorted(queries[0].carriers) if queries[0].carriers else None,
                "currency": queries[0].currency,
                "point_of_sale": queries[0].point_of_sale,
                "price_kinds": list(queries[0].price_kinds),
                "max_total": queries[0].max_total,
                "sort": sort,
                "limit": limit,
                "is_round_trip": single.is_round_trip if single else None,
            },
            "airports": [
                _airport(airport_rows.get(code), code) for code in all_codes
            ],
            "journeys": [_journey(journey) for journey in result.journeys],
            "cheapest": _journey(result.cheapest) if result.cheapest else None,
            "cheapest_by_carrier": [
                _journey(journey) for journey in result.cheapest_by_carrier
            ],
            "price_calendar": [
                {
                    "depart_date": day.depart_date.isoformat(),
                    "total_amount": day.total_amount,
                    "carrier": day.carrier,
                    "carrier_name": CARRIER_NAMES.get(day.carrier),
                }
                for day in result.price_calendar
            ],
            "n_combinations": result.n_combinations,
            "n_carriers": result.n_carriers,
            "n_fares": len(fares),
            "unavailable": list(result.unavailable),
            "latest_observed_at": max(observed) if observed else None,
            "rules": {
                "date_order": "다음 구간은 앞 구간보다 먼저 출발할 수 없습니다(날짜 기준).",
                "same_carrier": (
                    "편도 가격을 아직 수집하지 않아 구간 가격이 왕복 달력의 방향별 "
                    "구성가격입니다. 그 값은 같은 항공사 왕복 세트 안에서만 "
                    "유효하므로 한 여정은 한 항공사로만 조합합니다."
                ),
                "estimated": (
                    "총액은 관측된 구간 가격의 합이며 실제 결제 금액이 아닙니다. "
                    "구간마다 근거 관측 ID를 함께 제공합니다."
                ),
                "flight_number": "현재 수집하지 않음",
                "departure_time": "현재 수집하지 않음",
                "arrival_time": "현재 수집하지 않음",
            },
        }

    @app.get("/api/legend-itinerary")
    async def legend_journeys(
        origins: Annotated[str, Query(description="쉼표로 구분한 출발 공항")],
        destinations: Annotated[str, Query(description="쉼표로 구분한 도착 공항")],
        required: Annotated[
            str | None, Query(description="반드시 모두 방문할 공항. 비워도 됨")
        ] = None,
        candidates: Annotated[
            str | None, Query(description="부분집합과 순서를 모두 탐색할 추가 방문 후보")
        ] = None,
        max_visits: Annotated[
            int,
            Query(
                ge=1,
                le=itinerary.MAX_LEGEND_VISITS,
                description="중복을 제외한 최대 방문지 수",
            ),
        ] = 4,
        date_from: Annotated[date | None, Query(description="항공편 출발일 시작")] = None,
        date_to: Annotated[date | None, Query(description="항공편 출발일 끝")] = None,
        min_nights: Annotated[
            int, Query(ge=0, le=365, description="항공 구간 사이 최소 일수")
        ] = 0,
        max_nights: Annotated[
            int | None, Query(ge=0, le=365, description="항공 구간 사이 최대 일수")
        ] = None,
        carriers: Annotated[str | None, Query(description="쉼표로 구분한 항공사 코드")] = None,
        price_kinds: Annotated[
            str | None, Query(description=f"쉼표로 구분. 허용: {','.join(itinerary.PRICE_KINDS)}")
        ] = None,
        currency: Annotated[str, Query(min_length=3, max_length=3)] = itinerary.DEFAULT_CURRENCY,
        point_of_sale: Annotated[str, Query()] = itinerary.DEFAULT_POINT_OF_SALE,
        max_total: Annotated[int | None, Query(gt=0, description="항공 총액 상한")] = None,
        sort: Annotated[str, Query(description=f"허용: {','.join(itinerary.SORTS)}")] = "price",
        limit: Annotated[int, Query(ge=1, le=itinerary.MAX_LIMIT)] = itinerary.DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """필수 방문지와 후보지의 부분집합·순열을 모두 탐색한다.

        첫 이동과 마지막 이동은 항상 항공편이다. 방문지 사이에서는 같은 국가면
        아직 교통수단을 모르는 비용 0의 가상 국내 이동으로 잇고, 국가가 바뀌면
        실제 항공 가격이 있어야 한다. 첫 방문지를 마지막에 한 번 더 방문하는
        닫힌 동선 외의 중복 방문은 만들지 않는다.
        """
        origin_codes = _normalize_iata_list(origins, "origins")
        required_codes = _normalize_optional_iata_list(required, "required")
        candidate_codes = _normalize_optional_iata_list(candidates, "candidates")
        destination_codes = _normalize_iata_list(destinations, "destinations")
        selected_carriers = _codes(carriers)
        kinds = tuple(_codes(price_kinds) or ())
        all_codes = tuple(dict.fromkeys(
            origin_codes + required_codes + candidate_codes + destination_codes
        ))

        query_options = {
            "date_from": date_from,
            "date_to": date_to,
            "min_nights": min_nights,
            "max_nights": max_nights,
            "carriers": frozenset(selected_carriers) if selected_carriers else None,
            "currency": currency.upper(),
            "point_of_sale": point_of_sale.upper(),
            "price_kinds": tuple(kind.lower() for kind in kinds) or itinerary.PRICE_KINDS,
            "max_total": max_total,
            "sort": sort,
            "limit": limit,
        }

        try:
            with closing(_readonly_connection(app.state.db_path)) as conn:
                airport_rows = {
                    row["iata"]: row
                    for row in conn.execute(
                        "SELECT * FROM airport WHERE iata IN "
                        f"({', '.join('?' for _ in all_codes)})",
                        all_codes,
                    )
                }
                unknown = [code for code in all_codes if code not in airport_rows]
                if unknown:
                    raise itinerary.QueryError(
                        "공항 마스터에 없는 공항: " + ", ".join(unknown)
                    )
                country_map = {
                    code: airport_rows[code]["country"] for code in all_codes
                }
                paths = itinerary.expand_legend_paths(
                    origin_codes,
                    required_codes,
                    candidate_codes,
                    destination_codes,
                    country_map,
                    max_visits=max_visits,
                )
                path_queries = [
                    (path, itinerary.legend_flight_query(path, **query_options))
                    for path in paths
                ]

                # 모든 동선의 실제 항공 방향을 한 번에 읽고 각 순열 탐색에 재사용한다.
                unique_legs: dict[tuple[str, str], itinerary.LegQuery] = {}
                for _, query in path_queries:
                    for leg in query.legs:
                        unique_legs.setdefault((leg.origin, leg.destination), leg)
                first_query = path_queries[0][1]
                fare_query = itinerary.JourneyQuery(
                    legs=tuple(unique_legs.values()),
                    carriers=first_query.carriers,
                    currency=first_query.currency,
                    point_of_sale=first_query.point_of_sale,
                    price_kinds=first_query.price_kinds,
                    max_total=first_query.max_total,
                    sort=first_query.sort,
                    limit=first_query.limit,
                    _allow_ground_gaps=True,
                )
                fares = itinerary.load_fares(conn, fare_query)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail="가격 DB가 아직 없습니다.") from exc
        except itinerary.QueryError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(
                status_code=503, detail=f"가격 DB를 읽을 수 없습니다: {exc}"
            ) from exc

        try:
            result = itinerary.search_legend(
                fares, path_queries, sort=sort, limit=limit
            )
        except itinerary.QueryError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        observed = [fare.observed_at for fare in fares if fare.observed_at]
        unavailable = list(result.unavailable)
        return {
            "query": {
                "origins": origin_codes,
                "required_visits": required_codes,
                "candidate_visits": [
                    code for code in candidate_codes if code not in set(required_codes)
                ],
                "destinations": destination_codes,
                "max_visits": max_visits,
                "date_from": date_from.isoformat() if date_from else None,
                "date_to": date_to.isoformat() if date_to else None,
                "min_nights": min_nights,
                "max_nights": max_nights,
                "carriers": sorted(first_query.carriers) if first_query.carriers else None,
                "currency": first_query.currency,
                "point_of_sale": first_query.point_of_sale,
                "price_kinds": list(first_query.price_kinds),
                "max_total": max_total,
                "sort": sort,
                "limit": limit,
            },
            "airports": [_airport(airport_rows.get(code), code) for code in all_codes],
            "journeys": [_legend_journey(value) for value in result.journeys],
            "cheapest": _legend_journey(result.cheapest) if result.cheapest else None,
            "cheapest_by_carrier": [
                _legend_journey(value) for value in result.cheapest_by_carrier
            ],
            "price_calendar": [
                {
                    "depart_date": day.depart_date.isoformat(),
                    "total_amount": day.total_amount,
                    "carrier": day.carrier,
                    "carrier_name": CARRIER_NAMES.get(day.carrier),
                }
                for day in result.price_calendar
            ],
            "n_path_patterns": result.n_path_patterns,
            "n_combinations": result.n_combinations,
            "n_carriers": result.n_carriers,
            "n_fares": len(fares),
            "n_unavailable": len(unavailable),
            "unavailable": unavailable[:200],
            "latest_observed_at": max(observed) if observed else None,
            "rules": {
                "required": "필수 방문지는 순서와 관계없이 모두 방문합니다.",
                "candidates": "후보 방문지는 0개 이상 골라 가능한 순서를 모두 탐색합니다.",
                "revisit": (
                    "첫 방문지를 마지막에 한 번 더 방문하는 닫힌 동선만 중복을 허용합니다."
                ),
                "ground": (
                    "같은 국가의 방문지 사이는 임시 가상 이동입니다. 비용과 이동 시간은 "
                    "총액·일정에 포함하지 않습니다."
                ),
                "flight": (
                    "출발 공항에서 첫 방문지, 마지막 방문지에서 도착 공항은 반드시 "
                    "저장된 항공 가격으로 연결합니다. 국가가 바뀌는 중간 구간도 항공입니다."
                ),
                "same_carrier": (
                    "편도 가격을 아직 수집하지 않아 모든 항공 구간은 한 항공사 안에서만 "
                    "조합합니다."
                ),
                "estimated": "총액은 근거가 있는 항공 구간 가격만 더한 추정치입니다.",
            },
        }

    @app.get("/api/lowest")
    async def lowest(
        origins: Annotated[str, Query(description="쉼표로 구분한 출발·복귀 공항")],
        candidates: Annotated[str, Query(description="쉼표로 구분한 목적지 공항")],
        date_from: Annotated[date | None, Query(description="항공편 출발일 시작")] = None,
        date_to: Annotated[date | None, Query(description="항공편 출발일 끝")] = None,
        min_nights: Annotated[int, Query(ge=0, le=365)] = 0,
        max_nights: Annotated[int, Query(ge=0, le=365)] = 14,
        weekend: Annotated[bool, Query(description="금·토·일 안의 일정만")] = False,
        touch: Annotated[
            date | None, Query(description="이날 떠나거나 돌아오는 일정만, 날짜 짝마다 1건")
        ] = None,
        multi: Annotated[
            bool, Query(description="다구간: 왕복에 더해 한 도시로 들어가 다른 도시에서 돌아오는 여정")
        ] = False,
        include: Annotated[
            str | None, Query(description="다구간에서 들어가거나 나오는 곳으로 꼭 넣을 공항. 쉼표로 여럿이면 그중 하나")
        ] = None,
        soon: Annotated[
            bool, Query(description="다구간에서 도시 짝마다 싼 날 대신 빠른 날을 남긴다")
        ] = False,
        people: Annotated[int, Query(ge=1, le=bag.MAX_PEOPLE, description="일행 수(수하물을 나눌 사람)")] = 1,
        bags: Annotated[
            int, Query(ge=0, le=bag.MAX_PEOPLE, description="일행이 맡길 위탁수하물 수. 0이면 따지지 않는다")
        ] = 0,
    ) -> dict[str, Any]:
        """목적지 1곳 왕복을 목적지·출발일마다 최저 1건씩 돌려준다.

        ``multi``면 왕복에 (들어가는 도시, 나오는 도시) 짝을 더해 돌려준다.
        두 항공 구간은 같은 항공사다. ``total_amount``는 항공권만이고, 도시 사이 철도비는
        ``rail``에, 둘을 더한 예상가는 ``estimate_amount``에 따로 싣는다. 철도로 이어지지
        않는 도시 짝은 빼고, 왕복만 되는(다른 곳과 이어지지 않는) 곳은 ``no_rail``로 알린다.
        ``touch``가 없으면 짝마다 ``OPEN_JAW_PER_ROUTE``건만 싣는다.

        ``trips``는 목적지를 통틀어 출발일·복귀일 짝마다의 최저 총액이다(달력용).
        ``multi``면 철도비까지 더한 예상가다.

        ``bags``가 있으면 일행이 나눠 낸 1인당 수하물 부담금(왕복)을 더한 값으로 고르고,
        ``bag_amount``에 따로 싣는다. ``estimate_amount``와 ``trips``에는 들어 있다.
        """
        check_bags(people, bags)
        if touch:
            # 닿을 수 있는 날짜만 읽는다. 사용자가 정한 기간보다 넓히지는 않는다.
            reach = timedelta(days=max_nights)
            date_from = max(filter(None, (date_from, touch - reach)))
            date_to = min(filter(None, (date_to, touch + reach)))
        origin_codes = _normalize_iata_list(origins, "origins")
        candidate_codes = _normalize_iata_list(candidates, "candidates")
        include_codes = _normalize_optional_iata_list(include, "include") if multi else []
        if not set(include_codes) <= set(candidate_codes):
            raise HTTPException(status_code=422, detail="include는 candidates 안에 있어야 합니다.")
        if multi and len(candidate_codes) < 2:
            raise HTTPException(status_code=422, detail="다구간은 목적지가 2곳 이상 필요합니다.")
        if multi and max_nights < min_nights:
            raise HTTPException(status_code=422, detail="max_nights가 min_nights보다 작습니다.")
        all_codes = tuple(dict.fromkeys(origin_codes + candidate_codes))
        try:
            with closing(_readonly_connection(app.state.db_path)) as conn:
                airport_rows = {
                    row["iata"]: row
                    for row in conn.execute(
                        "SELECT * FROM airport WHERE iata IN "
                        f"({', '.join('?' for _ in all_codes)})",
                        all_codes,
                    )
                }
                unknown = [code for code in all_codes if code not in airport_rows]
                if unknown:
                    raise itinerary.QueryError(
                        "공항 마스터에 없는 공항: " + ", ".join(unknown)
                    )
                paths = itinerary.expand_legend_paths(
                    origin_codes,
                    (),
                    candidate_codes,
                    origin_codes,
                    {code: airport_rows[code]["country"] for code in all_codes},
                    max_visits=1,
                )
                path_queries = [
                    (path, itinerary.legend_flight_query(
                        path,
                        date_from=date_from,
                        date_to=date_to,
                        min_nights=min_nights,
                        max_nights=max_nights,
                    ))
                    for path in paths
                ]
                legs = {
                    (leg.origin, leg.destination): leg
                    for _, query in path_queries
                    for leg in query.legs
                }
                fares = itinerary.load_fares(conn, itinerary.JourneyQuery(
                    legs=tuple(legs.values()), _allow_ground_gaps=True
                ))
            links, linked, rate = {}, set(), None
            if multi or bags:
                rate = await asyncio.to_thread(current_rate)
            if bags:
                fares = bag.add_share(fares, people, bags, rate.krw_per_jpy)
            if multi:
                links = rail.links(candidate_codes, date.today())
                linked = {code for pair in links for code in pair}
                links |= {(code, code): rail.Link(0, 0, None) for code in candidate_codes}
                found, pairs = itinerary.lowest_open_jaw(
                    fares, origin_codes, candidate_codes, include=include_codes,
                    min_nights=min_nights, max_nights=max_nights,
                    weekend_only=weekend, touch=touch, soon=soon,
                    per_route=None if touch else OPEN_JAW_PER_ROUTE,
                    ground={pair: link.won(rate.krw_per_jpy) for pair, link in links.items()},
                )
            else:
                found, pairs = itinerary.lowest_by_departure(
                    fares, path_queries, weekend_only=weekend, touch=touch
                )
                found = {(visit,): lows for visit, lows in found.items()}
                pairs = {days: (total, (visit,)) for days, (total, visit) in pairs.items()}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail="가격 DB가 아직 없습니다.") from exc
        except itinerary.QueryError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(
                status_code=503, detail=f"가격 DB를 읽을 수 없습니다: {exc}"
            ) from exc

        def with_extras(visits: tuple[str, ...], total: int) -> dict[str, Any]:
            if not multi:
                return {"estimate_amount": total} if bags else {}
            link = links[visits]
            won = link.won(rate.krw_per_jpy)
            return {
                "rail": {"amount": won, "yen": link.yen, "minutes": link.minutes,
                         "kind": link.kind} if link.kind else None,
                "estimate_amount": total + won,
            }

        observed = [fare.observed_at for fare in fares if fare.observed_at]
        result = {
            "destinations": [
                {
                    "airport": _airport(airport_rows[visits[0]], visits[0]),
                    "visits": list(dict.fromkeys(visits)),
                    "journeys": [
                        {
                            "depart_date": low.air_journey.depart_date.isoformat(),
                            "last_date": low.air_journey.last_date.isoformat(),
                            "same_price_returns": [
                                day.isoformat() for day in low.same_price_returns
                            ],
                            "nights": low.air_journey.duration_days,
                            **air_amounts(low.air_journey, bags),
                            **with_extras(visits, low.air_journey.total_amount),
                            "carrier": low.air_journey.carrier,
                            "route": list(low.path.points),
                            "obs_ids": [fare.obs_id for fare in low.air_journey.fares],
                        }
                        for low in lows
                    ],
                }
                for visits, lows in found.items()
            ],
            "trips": [
                [depart.isoformat(), back.isoformat(), total, "-".join(visits)]
                for (depart, back), (total, visits) in sorted(pairs.items())
            ],
            "no_rail": [c for c in candidate_codes if c not in linked] if multi else [],
            "rate": {"krw_per_jpy": rate.krw_per_jpy, "day": rate.day} if rate else None,
            "bag_notes": bag.notes(CARRIER_NAMES) if bags else None,
            "carrier_names": CARRIER_NAMES,
            "latest_observed_at": max(observed) if observed else None,
        }
        add_yesterday([row for d in result["destinations"] for row in d["journeys"]])
        return result

    @app.get("/api/history")
    def price_history(
        obs: Annotated[str, Query(pattern=r"^\d{1,12},\d{1,12}$",
                                  description="일정의 obs_ids(가는 편,오는 편)")],
    ) -> dict[str, Any]:
        """왕복 한 건의 최근 날짜별 총액과, 비슷한 표가 3일 뒤 어떻게 됐는지의 백분율."""
        ids, today = [int(i) for i in obs.split(",")], history.today_kst()
        try:
            with closing(_readonly_connection(app.state.db_path)) as conn:
                legs = [conn.execute("SELECT carrier, travel_date FROM price_obs WHERE obs_id = ?",
                                     (i,)).fetchone() for i in ids]
                if not all(legs):
                    raise HTTPException(status_code=404, detail="없는 관측입니다.")
                return {
                    "days": history.price_days(conn, ids, today),
                    "window_days": history.HISTORY_DAYS,
                    "wait_days": history.WAIT_DAYS,
                    "odds": history.odds(conn, legs[0]["carrier"],
                                         date.fromisoformat(legs[0]["travel_date"]), today),
                }
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail="가격 DB가 아직 없습니다.") from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=f"가격 DB를 읽을 수 없습니다: {exc}") from exc

    @app.get("/api/detours")
    def detours(
        origins: Annotated[str, Query(description="쉼표로 구분한 출발·복귀 공항")],
        destinations: Annotated[str, Query(description="쉼표로 구분한 원래 목적지 공항")],
        via: Annotated[str, Query(description="쉼표로 구분한, 대신 드나들어도 되는 공항")],
        date_from: Annotated[date | None, Query(description="항공편 출발일 시작")] = None,
        date_to: Annotated[date | None, Query(description="항공편 출발일 끝")] = None,
        min_nights: Annotated[int, Query(ge=0, le=365)] = 0,
        max_nights: Annotated[int, Query(ge=0, le=365)] = 14,
        weekend: Annotated[bool, Query(description="금·토·일 안의 일정만")] = False,
        touch: Annotated[
            date | None, Query(description="이날 떠나거나 돌아오는 일정만, 날짜 짝마다 1건")
        ] = None,
        outside: Annotated[
            bool, Query(description="들어가는 곳과 나오는 곳이 모두 목적지 밖인 것만")
        ] = False,
        people: Annotated[int, Query(ge=1, le=bag.MAX_PEOPLE, description="일행 수(수하물을 나눌 사람)")] = 1,
        bags: Annotated[
            int, Query(ge=0, le=bag.MAX_PEOPLE, description="일행이 맡길 위탁수하물 수. 0이면 따지지 않는다")
        ] = 0,
    ) -> dict[str, Any]:
        """목적지로 바로 가는 것보다, 다른 도시로 드나들며 철도를 타는 편이 싼 일정.

        목적지 도시마다 예상가가 낮은 순이다. ``saving_amount``는 날짜가 같은 직행 왕복
        최저가에서 철도비까지 더한 예상가를 뺀 값이다. 철도가 없는 목적지는 빠진다.
        ``bags``가 있으면 직행과 우회 모두 1인당 수하물 부담금을 더해 견준다.
        """
        check_bags(people, bags)
        if touch:
            reach = timedelta(days=max_nights)
            date_from = max(filter(None, (date_from, touch - reach)))
            date_to = min(filter(None, (date_to, touch + reach)))
        homes = _normalize_iata_list(origins, "origins")
        targets: dict[str, list[str]] = {}
        for code in _normalize_iata_list(destinations, "destinations"):
            if rail.city(code):
                targets.setdefault(rail.city(code), []).append(code)
        rate = current_rate()
        if not targets:
            return {"detours": [], "rate": {"krw_per_jpy": rate.krw_per_jpy, "day": rate.day}}
        stops = [code for code in dict.fromkeys(
            [c for codes in targets.values() for c in codes] + _normalize_iata_list(via, "via")
        ) if rail.city(code)]
        links = rail.links(stops, date.today())
        try:
            legs = tuple(
                itinerary.LegQuery(*pair, date_from=date_from, date_to=date_to)
                for home in homes for stop in stops for pair in ((home, stop), (stop, home))
            )
            with closing(_readonly_connection(app.state.db_path)) as conn:
                fares = itinerary.load_fares(
                    conn, itinerary.JourneyQuery(legs=legs, _allow_ground_gaps=True))
            if bags:
                fares = bag.add_share(fares, people, bags, rate.krw_per_jpy)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail="가격 DB가 아직 없습니다.") from exc
        except itinerary.QueryError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(
                status_code=503, detail=f"가격 DB를 읽을 수 없습니다: {exc}"
            ) from exc

        def row(city: str, codes: list[str], value: itinerary.Detour) -> dict[str, Any]:
            journey = value.air_journey
            out, back = journey.fares
            a, b = out.destination, back.origin
            inside = city in (rail.city(a), rail.city(b))
            rides = [links[stop, codes[0]] for stop in (a, b) if rail.city(stop) != city]
            return {
                "target": codes[0],
                "depart_date": journey.depart_date.isoformat(),
                "last_date": journey.last_date.isoformat(),
                "same_price_returns": [],
                "nights": journey.duration_days,
                **air_amounts(journey, bags),
                "rail": {
                    "amount": value.ground_amount,
                    "yen": sum(link.yen for link in rides),
                    "minutes": value.ground_minutes,
                    "kind": max(rides, key=lambda link: link.yen).kind,
                },
                "estimate_amount": value.estimate,
                "direct_amount": value.direct.total_amount,
                "direct_carrier": value.direct.carrier,
                "saving_amount": value.saving,
                "carrier": journey.carrier,
                # 드나드는 곳이 모두 목적지 밖이면 그 사이에 목적지를 끼운다.
                "route": [out.origin, a, *([] if inside else [codes[0]]), b, back.destination],
                "obs_ids": [fare.obs_id for fare in journey.fares],
                "direct_obs_ids": [fare.obs_id for fare in value.direct.fares],
            }

        rows = []
        for city, codes in targets.items():
            # 고르지 않은 같은 도시 공항도 목적지로 친다(직행을 놓치면 절약액이 부푼다).
            ground = {
                stop: (0, 0) if rail.city(stop) == city else (
                    links[stop, codes[0]].won(rate.krw_per_jpy), links[stop, codes[0]].minutes)
                for stop in stops
            }
            rows += [row(city, codes, value) for value in itinerary.find_detours(
                fares, homes, ground, min_nights=min_nights, max_nights=max_nights,
                weekend_only=weekend, touch=touch, outside=outside)]
        add_yesterday(rows)
        return {"detours": rows, "rate": {"krw_per_jpy": rate.krw_per_jpy, "day": rate.day}}

    @app.get("/api/trip/places")
    def trip_places() -> dict[str, Any]:
        """여정 추천에서 고를 수 있는 곳 → [경도, 위도]."""
        return {"places": trip.places(), "max_places": trip.MAX_PLACES}

    @app.get("/api/trip")
    def trip_plans(
        origins: Annotated[str, Query(description="쉼표로 구분한 출발·복귀 공항")],
        places: Annotated[str, Query(description="쉼표로 구분한, 꼭 갈 곳")],
        date_from: Annotated[date | None, Query(description="항공편 출발일 시작")] = None,
        date_to: Annotated[date | None, Query(description="항공편 출발일 끝")] = None,
        min_nights: Annotated[int, Query(ge=0, le=30)] = 3,
        max_nights: Annotated[int, Query(ge=0, le=30)] = 7,
    ) -> dict[str, Any]:
        """갈 곳을 모두 도는 여정을 성격별로 최대 4개 추천한다.

        드나드는 공항과 도는 순서까지 고른다. ``total_amount``는 항공권만이고 현지 이동비는
        ``ground``에 어림값으로 따로 싣는다. ``plain``은 같은 날짜에 같은 곳을 도는 보통 왕복이다.
        """
        if max_nights < min_nights:
            raise HTTPException(status_code=422, detail="max_nights가 min_nights보다 작습니다.")
        homes = _normalize_iata_list(origins, "origins")
        wanted = [name.strip() for name in places.split(",") if name.strip()]
        rate = current_rate()
        try:
            legs = tuple(
                itinerary.LegQuery(*pair, date_from=date_from, date_to=date_to)
                for home in homes for gate in trip.gateways()
                for pair in ((home, gate), (gate, home))
            )
            with closing(_readonly_connection(app.state.db_path)) as conn:
                fares = itinerary.load_fares(
                    conn, itinerary.JourneyQuery(legs=legs, _allow_ground_gaps=True))
            picks = trip.recommend(trip.find_plans(
                fares, homes, wanted, today=date.today(), krw_per_jpy=rate.krw_per_jpy,
                min_nights=min_nights, max_nights=max_nights))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail="가격 DB가 아직 없습니다.") from exc
        except (itinerary.QueryError, trip.TripError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(
                status_code=503, detail=f"가격 DB를 읽을 수 없습니다: {exc}"
            ) from exc

        def row(plan: trip.Plan) -> dict[str, Any]:
            out, back = plan.out, plan.back
            legs = [(out.travel_date.isoformat(), out.origin, out.destination),
                    (back.travel_date.isoformat(), back.origin, back.destination)]
            return {
                "depart_date": legs[0][0],
                "last_date": legs[1][0],
                "nights": plan.nights,
                "carrier": out.carrier,
                "route": [out.origin, out.destination, back.origin, back.destination],
                "stops": list(plan.route.stops),
                "extra": list(plan.extra),
                "hops": [{"origin": h.origin, "destination": h.destination, "yen": h.yen,
                          "amount": rail.Link(h.yen, h.minutes, h.kind).won(rate.krw_per_jpy),
                          "minutes": h.minutes, "kind": h.kind} for h in plan.route.hops],
                "ground": {"amount": plan.ground, "yen": plan.route.yen,
                           "minutes": plan.route.minutes},
                "amounts": [out.amount, back.amount],
                "obs_ids": [out.obs_id, back.obs_id],
                "observed_at": min(filter(None, (out.observed_at, back.observed_at)), default=None),
                "total_amount": plan.air,
                "estimate_amount": plan.estimate,
                "google_url": flightcheck.google_url(legs, out.carrier),
            }

        rows = [{
            "style": pick.style, **row(pick.plan),
            "plain": row(pick.plain) if pick.plain else None,
            "others": [row(plan) for plan in pick.others],
        } for pick in picks]
        observed = [f.observed_at for f in fares if f.observed_at]
        return {
            "trips": rows,
            "rate": {"krw_per_jpy": rate.krw_per_jpy, "day": rate.day},
            "carrier_names": CARRIER_NAMES,
            "latest_observed_at": max(observed) if observed else None,
        }

    @app.get("/api/trip/check")
    def trip_check(
        obs: Annotated[str, Query(pattern=r"^\d{1,12},\d{1,12}$",
                                  description="여정의 obs_ids(가는 편,오는 편)")],
    ) -> dict[str, Any]:
        """여정 1건의 편명·시각·가격을 구글에서 확인한다.

        관측 번호만 받는다. 아무 노선이나 대신 찾아 주는 통로가 되지 않게 하려는 것이다.
        ``checked``가 거짓이면 확인하지 못한 것이지 매진이 아니다.
        """
        ids = [int(i) for i in obs.split(",")]
        try:
            with closing(_readonly_connection(app.state.db_path)) as conn:
                found = {row["obs_id"]: row for row in conn.execute(
                    "SELECT * FROM price_obs_on_sale WHERE obs_id IN (?, ?)", ids)}
                if len(found) != 2:
                    raise HTTPException(status_code=404, detail="지금 팔지 않는 관측입니다.")
                out, back = found[ids[0]], found[ids[1]]
                gates = trip.gateways()
                if (out["carrier"] != back["carrier"] or out["destination"] not in gates
                        or back["origin"] not in gates or out["travel_date"] > back["travel_date"]):
                    raise HTTPException(status_code=422, detail="한 여정의 두 구간이 아닙니다.")

                def ours(origin: str, destination: str, day: str) -> int | None:
                    return conn.execute(
                        "SELECT min(amount) FROM price_obs_on_sale WHERE carrier = ? AND origin = ?"
                        " AND destination = ? AND travel_date = ? AND trip_type IN ('RT_OUT', 'RT_IN')"
                        " AND currency = 'KRW'",
                        (out["carrier"], origin, destination, day)).fetchone()[0]

                days = out["travel_date"], back["travel_date"]
                pairs = [(out["origin"], out["destination"]), (back["destination"], back["origin"])]
                known = {
                    (home, city): (ours(home, city, days[0]), ours(city, home, days[1]))
                    for home, city in pairs
                }
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail="가격 DB가 아직 없습니다.") from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=f"가격 DB를 읽을 수 없습니다: {exc}") from exc

        found, gaps, why = {}, [], None
        for pair in dict.fromkeys(pairs):
            try:
                found[pair] = app.state.checker.round_trip(out["carrier"], *pair, *days)
            except flightcheck.Unavailable as exc:
                why = str(exc)
                continue
            if all(known[pair]):
                gaps.append(min(f.price for f in found[pair][1]) - sum(known[pair]))

        def leg(flights: list[flightcheck.Flight], judge, airport: str, at: str) -> list[dict[str, Any]]:
            low = min(f.price for f in flights)
            return [{"number": f.number, "departs": f.departs, "arrives": f.arrives,
                     "surcharge": f.price - low, "ok": judge(airport, getattr(f, at)[11:])}
                    for f in flights]

        return {
            "checked": len(found) == len(set(pairs)),
            "reason": why,
            "out": leg(found[pairs[0]][0], trip.arrival_ok, pairs[0][1], "arrives")
            if pairs[0] in found else [],
            "back": leg(found[pairs[1]][1], trip.departure_ok, pairs[1][1], "departs")
            if pairs[1] in found else [],
            # 같은 항공사 왕복 총액이 우리 관측의 합과 얼마나 다른지. 가장 크게 어긋난 값이다.
            "gap_amount": max(gaps, key=abs) if gaps else None,
        }

    return app


app = create_app()


class _BrowserOpeningServer(uvicorn.Server):
    """소켓을 연 뒤 브라우저를 실행하되 서버는 현재 콘솔에서 계속 실행한다."""

    def __init__(self, config: uvicorn.Config, opener: str, url: str) -> None:
        super().__init__(config)
        self.opener = opener
        self.url = url

    async def startup(self, sockets: list[Any] | None = None) -> None:
        await super().startup(sockets=sockets)
        if not self.started:
            return
        try:
            result = subprocess.run([self.opener, self.url], check=False)
        except OSError as exc:
            print(f"브라우저를 열지 못했습니다: {exc}\n직접 여세요: {self.url}", file=sys.stderr)
        else:
            if result.returncode != 0:
                print(f"브라우저를 열지 못했습니다. 직접 여세요: {self.url}", file=sys.stderr)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="저장된 항공권 가격 조회 웹")
    parser.add_argument("--db", type=Path, default=db.DEFAULT_DB)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="서버가 준비된 뒤 기본 브라우저를 연다.",
    )
    args = parser.parse_args(argv)
    web_app = create_app(args.db)
    if not args.open_browser:
        uvicorn.run(web_app, host=args.host, port=args.port)
        return

    browser_host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
    url = f"http://{browser_host}:{args.port}"
    config = uvicorn.Config(web_app, host=args.host, port=args.port)
    server = _BrowserOpeningServer(
        config,
        opener=os.environ.get("FTD_BROWSER_OPENER", "xdg-open"),
        url=url,
    )
    try:
        server.run()
    except KeyboardInterrupt:
        # 직접 Server를 실행하는 경로에서도 Ctrl+C를 정상 종료로 취급한다.
        pass


if __name__ == "__main__":
    main()
