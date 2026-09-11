"""가격 조회 웹은 저장된 실제 진에어 응답으로 검증한다."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from ftd import db
from ftd.adapter import RawCapture
from ftd.jinair_adapter import JinAirAdapter
from ftd.web import CARRIER_NAMES, create_app

RAW = Path(__file__).parent / "fixtures" / "raw"
OUT = RAW / "jinair_icnkix_rt_20260909.json"
IN = RAW / "jinair_kixicn_rt_20260909.json"


class _ASGIClient:
    """네트워크 없이 ASGI 앱에 직접 요청하는 작은 테스트 클라이언트."""

    def __init__(self, app):
        self.app = app

    def get(self, path: str, **kwargs) -> httpx.Response:
        async def request() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.get(path, **kwargs)

        return asyncio.run(request())


def test_carrier_names_include_registered_adapters():
    assert CARRIER_NAMES == {
        "LJ": "진에어",
        "7C": "제주항공",
        "ZE": "이스타항공",
    }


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


@pytest.fixture
def web_client(tmp_path):
    path = tmp_path / "web.db"
    conn = db.connect(path)
    db.upsert_airports(
        conn,
        [
            {"iata": "ICN", "name": "서울/인천", "country": "KR"},
            {"iata": "KIX", "name": "오사카/간사이", "country": "JP"},
        ],
    )
    adapter = JinAirAdapter(profile_dir=None)
    for capture in (_capture(OUT), _capture(IN, inbound=True)):
        capture_id = db.insert_raw_capture(conn, "saved-real-response", capture)
        rows = adapter.parse(capture)
        db.insert_price_obs(
            conn,
            capture_id,
            capture.captured_at,
            adapter.parser_version,
            rows,
            parsed_at="2026-09-09T00:01:00Z",
        )
    conn.close()
    yield _ASGIClient(create_app(path))


def test_index_has_search_interface(web_client):
    response = web_client.get("/")
    assert response.status_code == 200
    assert "출발 공항" in response.text
    assert "가격 확인" in response.text
    assert "편명·실제 출발 시각·도착 시각은 아직 수집하지 않아" in response.text
    assert '<select id="origin"' in response.text
    assert '<select id="destination"' in response.text
    assert "<style" not in response.text


def test_airports_come_from_database(web_client):
    response = web_client.get("/api/airports")
    assert response.status_code == 200
    airports = response.json()["airports"]
    assert [(row["iata"], row["name"]) for row in airports] == [
        ("KIX", "오사카/간사이"),
        ("ICN", "서울/인천"),
    ]
    assert all(row["price_count"] > 0 for row in airports)
    assert response.json()["routes"] == [
        {"origin": "ICN", "destination": "KIX"},
        {"origin": "KIX", "destination": "ICN"},
    ]


def test_prices_returns_both_directions_and_capture_details(web_client):
    response = web_client.get("/api/prices", params={"origin": "icn", "destination": "kix"})
    assert response.status_code == 200
    payload = response.json()

    assert payload["route"]["origin"] == {
        "iata": "ICN", "name": "서울/인천", "country": "KR", "region": None, "tz": None,
    }
    assert payload["outbound"]["count"] == 180
    assert payload["outbound"]["lowest_amount"] == 78_000
    assert payload["return"]["count"] == 180
    assert payload["return"]["lowest_amount"] == 111_900

    row = payload["outbound"]["observations"][0]
    assert row["carrier"] == "LJ"
    assert row["carrier_name"] == "진에어"
    assert row["trip_type"] == "RT_OUT"
    assert row["capture"]["endpoint"] == "calendar_rt_out"
    assert row["capture"]["http_status"] == 200
    assert row["capture"]["body_sha256"]


def test_prices_date_filter_is_inclusive(web_client):
    response = web_client.get(
        "/api/prices",
        params={
            "origin": "ICN",
            "destination": "KIX",
            "date_from": "2026-09-15",
            "date_to": "2026-09-15",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert [row["travel_date"] for row in payload["outbound"]["observations"]] == [
        "2026-09-15"
    ]
    assert payload["outbound"]["observations"][0]["amount"] == 78_000


@pytest.mark.parametrize(
    "params,detail",
    [
        ({"origin": "IC", "destination": "KIX"}, "3자리 IATA"),
        ({"origin": "ICN", "destination": "ICN"}, "달라야"),
        (
            {
                "origin": "ICN",
                "destination": "KIX",
                "date_from": "2026-10-02",
                "date_to": "2026-10-01",
            },
            "늦을 수 없습니다",
        ),
    ],
)
def test_prices_rejects_invalid_search(web_client, params, detail):
    response = web_client.get("/api/prices", params=params)
    assert response.status_code == 422
    assert detail in response.json()["detail"]


def test_health_reports_empty_missing_database(tmp_path):
    client = _ASGIClient(create_app(tmp_path / "missing.db"))
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert not (tmp_path / "missing.db").exists()
