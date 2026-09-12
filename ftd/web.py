"""저장된 항공권 가격을 조회하는 읽기 전용 FastAPI 앱."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse

from ftd import db, itinerary

INDEX_HTML = Path(__file__).with_name("web.html")

CARRIER_NAMES = {
    "LJ": "진에어",
    "7C": "제주항공",
    "TW": "트리니티항공",
    "ZE": "이스타항공",
}

# `airport` 테이블은 항공사 응답으로만 채운다(db.upsert_airports). 이스타항공의
# 노선 API(departureRoute/arrivalRoute)는 stationCode만 주고 이름 필드가 없어서
# TKS 같은 공항은 이름 없이 저장된다. 여기 표시용 보조 매핑은 DB나 수집 규칙을
# 건드리지 않고 화면 표시에서만 빈 이름을 보완한다.
AIRPORT_NAME_FALLBACK = {
    "TKS": "도쿠시마",
}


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
FROM price_obs_latest AS p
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


def create_app(db_path: Path | str = db.DEFAULT_DB) -> FastAPI:
    """테스트에서는 임시 DB를 주입하고, 실행 시에는 data/ftd.db를 읽는다."""
    app = FastAPI(
        title="flymetothedeal 가격 조회",
        description="수집된 최신 항공권 가격을 읽기 전용으로 조회합니다.",
        version="0.1.0",
    )
    app.state.db_path = Path(db_path)

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def index() -> str:
        return INDEX_HTML.read_text(encoding="utf-8")

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        try:
            with closing(_readonly_connection(app.state.db_path)) as conn:
                price_count = conn.execute("SELECT count(*) FROM price_obs_latest").fetchone()[0]
                airport_count = conn.execute("SELECT count(*) FROM airport").fetchone()[0]
        except (FileNotFoundError, sqlite3.Error) as exc:
            return {"ok": False, "database": str(app.state.db_path), "detail": str(exc)}
        return {
            "ok": True,
            "database": str(app.state.db_path),
            "price_count": price_count,
            "airport_count": airport_count,
        }

    @app.get("/api/airports")
    async def airports() -> dict[str, Any]:
        try:
            with closing(_readonly_connection(app.state.db_path)) as conn:
                rows = conn.execute(
                    """
                    SELECT a.*, count(DISTINCT p.obs_id) AS price_count
                    FROM airport AS a
                    LEFT JOIN price_obs_latest AS p
                      ON p.origin = a.iata OR p.destination = a.iata
                    GROUP BY a.iata
                    ORDER BY a.country, a.name, a.iata
                    """
                ).fetchall()
                routes = conn.execute(
                    """
                    SELECT origin, destination FROM price_obs_latest
                    UNION
                    SELECT origin, destination FROM fare_override_live
                    ORDER BY origin, destination
                    """
                ).fetchall()
                carriers = conn.execute(
                    """
                    SELECT carrier, count(*) AS price_count FROM price_obs_latest
                    GROUP BY carrier ORDER BY carrier
                    """
                ).fetchall()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail="가격 DB가 아직 없습니다.") from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=f"가격 DB를 읽을 수 없습니다: {exc}") from exc
        return {
            "airports": [
                {**_airport(row, row["iata"]), "price_count": row["price_count"]}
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
                        SELECT max(observed_at) FROM price_obs_latest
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
