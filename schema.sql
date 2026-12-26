-- flymetothedeal 수집 스키마 (SQLite)
--
-- 3층 구조
--   1) raw_capture : 항공사 응답 원본(gzip BLOB). 파서를 고쳐도 재수집 없이
--                    전체 재파싱할 수 있어야 하므로 요청/응답을 통째로 남긴다.
--   2) price_obs   : 정규화된 가격 행. append-only. capture_id로 원본 역참조.
--   3) 마스터      : airport / route_snapshot / route_offer / fare_override
--
-- 하드 룰
--   * price_obs, raw_capture에 UPDATE/DELETE 금지 -> 주석이 아니라 트리거로 막는다.
--   * amount = 0은 파싱 실패다. 미판매는 NULL. -> CHECK로 막는다.
--   * 마이그레이션은 컬럼 추가만 허용한다.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ===========================================================================
-- 마스터: airport
-- ===========================================================================
-- 항공사가 실제로 취항한다고 응답한 공항만 들어온다. 손으로 목록을 적지 않는다
-- (일본만 공항이 97개다. 우리가 아는 숫자를 하드코딩하면 나머지가 FK로 터진다).
-- 채우는 경로는 어댑터의 공항 목록 응답 -> db.upsert_airports 하나뿐이다.
-- price_obs와 달리 마스터이므로 갱신을 허용한다(항공사가 이름을 바꿀 수 있다).
CREATE TABLE IF NOT EXISTS airport (
    iata       TEXT PRIMARY KEY
               CHECK (length(iata) = 3 AND iata = upper(iata)),
    name       TEXT,                         -- 응답에 있으면 채운다
    country    TEXT,                         -- 응답에 있으면 채운다
    region     TEXT,
    tz         TEXT,                         -- IANA tz. 응답에 없으면 NULL
    source_capture_id TEXT REFERENCES raw_capture(capture_id),  -- 어느 응답에서 왔나
    added_at   TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- ===========================================================================
-- 1층: raw_capture — 항공사 응답 원본
-- ===========================================================================
-- 한 번의 HTTP 요청 = 1행. 전송 실패(응답을 못 받음)도 행으로 남긴다.
-- 이 테이블은 불변이다. 재파싱은 이 행을 고치는 게 아니라 price_obs에
-- 새 parser_version으로 다시 append하는 것이다.
CREATE TABLE IF NOT EXISTS raw_capture (
    capture_id      TEXT PRIMARY KEY,            -- uuid4
    run_id          TEXT NOT NULL,               -- 수집 러너 실행 1회
    carrier         TEXT NOT NULL,               -- 어댑터의 carrier 코드. 예: LJ
    endpoint        TEXT NOT NULL,               -- 어댑터가 정한 논리 이름
    captured_at     TEXT NOT NULL,               -- UTC ISO8601. 요청을 보낸 시각

    -- 요청한 것. 파싱을 못 해도 "무엇을 물었는지"는 남아야 한다.
    request_url     TEXT NOT NULL,
    request_method  TEXT NOT NULL DEFAULT 'GET',
    request_body    TEXT,                        -- POST 본문. 없으면 NULL
    req_origin      TEXT NOT NULL,
    req_destination TEXT NOT NULL,
    req_trip_type   TEXT NOT NULL CHECK (req_trip_type IN ('OW', 'RT')),
    req_pos         TEXT NOT NULL,               -- point of sale. 예: KOR
    req_currency    TEXT NOT NULL,
    req_date_from   TEXT NOT NULL,               -- 조회 대상 여행일 범위
    req_date_to     TEXT NOT NULL,

    -- 받은 것
    http_status     INTEGER,                     -- 전송 실패면 NULL
    transport_error TEXT,                        -- 응답 자체를 못 받은 이유
    content_type    TEXT,
    body_gzip       BLOB,                        -- 응답 본문 원본(gzip)
    body_bytes      INTEGER,                     -- 압축 전 바이트 수
    body_sha256     TEXT,                        -- 압축 전 본문의 sha256

    -- capture 시점의 어댑터/파서 버전. 이 응답을 만들어낸 요청 코드가
    -- 어느 버전이었는지 고정한다. 재파싱 결과의 버전은 price_obs에 따로 남는다.
    parser_version  TEXT NOT NULL,

    CHECK (http_status IS NOT NULL OR transport_error IS NOT NULL),
    CHECK (body_gzip IS NULL OR body_bytes IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_cap_run   ON raw_capture(run_id);
CREATE INDEX IF NOT EXISTS idx_cap_route ON raw_capture(carrier, req_origin, req_destination, captured_at);
CREATE INDEX IF NOT EXISTS idx_cap_time  ON raw_capture(captured_at);

CREATE TRIGGER IF NOT EXISTS raw_capture_no_update
BEFORE UPDATE ON raw_capture
BEGIN
    SELECT RAISE(ABORT, 'raw_capture is immutable: UPDATE 금지');
END;

CREATE TRIGGER IF NOT EXISTS raw_capture_no_delete
BEFORE DELETE ON raw_capture
BEGIN
    SELECT RAISE(ABORT, 'raw_capture is immutable: DELETE 금지');
END;

-- ===========================================================================
-- 2층: price_obs — 정규화된 가격 행 (APPEND-ONLY)
-- ===========================================================================
-- 자연키(= "같은 가격 계열"을 정하는 축):
--     carrier, origin, destination, travel_date,
--     trip_type, point_of_sale, currency, price_kind
-- 이 중 하나라도 빠지면 서로 다른 가격이 같은 행으로 뭉개진다. 실측 근거:
--     KIX->ICN / RT / KOR = 111,900원,  KIX->ICN / OW / JPN = 149,200원
--         -> trip_type, point_of_sale 필수
--     달력 표시 78,000원 vs 실제 조회 76,500원
--         -> price_kind(calendar/availability) 필수
--
-- 자연키는 UNIQUE가 아니다. 같은 자연키를 매일 관측해서 쌓는 게 목적이고,
-- 파서를 고쳐 재파싱하면 같은 자연키가 새 parser_version으로 또 들어온다.
--
-- trip_type
--   OW      편도. 다구간 DP는 이것만 읽는다.
--   RT_OUT  왕복 세트의 가는 편
--   RT_IN   왕복 세트의 오는 편
-- calendar RT 가격은 방향별로 독립된 구성가격이다. 실제 여정에
-- 종속되는 availability만 itinerary_key/pair_date로 세트를 묶는다.
CREATE TABLE IF NOT EXISTS price_obs (
    obs_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    capture_id     TEXT NOT NULL REFERENCES raw_capture(capture_id),
    observed_at    TEXT NOT NULL,             -- capture 시각을 그대로 물려받는다
    parsed_at      TEXT NOT NULL,             -- 이 행을 만든 파싱 시각
    parser_version TEXT NOT NULL,             -- 이 행을 만든 파서 버전

    -- --- 자연키 8 컬럼. 전부 NOT NULL. ---
    carrier        TEXT NOT NULL,
    origin         TEXT NOT NULL REFERENCES airport(iata),
    destination    TEXT NOT NULL REFERENCES airport(iata),
    travel_date    TEXT NOT NULL,             -- 이 구간의 출발일 (응답에 실린 값)
    trip_type      TEXT NOT NULL CHECK (trip_type IN ('OW', 'RT_OUT', 'RT_IN')),
    point_of_sale  TEXT NOT NULL,             -- 판매 국가. 예: KOR, JPN
    currency       TEXT NOT NULL CHECK (length(currency) = 3),
    price_kind     TEXT NOT NULL CHECK (price_kind IN ('calendar', 'availability')),
    -- --- 자연키 끝 ---

    -- 통화의 최소 단위 정수. KRW/JPY는 원/엔 그대로다.
    -- 부동소수점을 쓰지 않는다 — 경로 합산에서 76500.00000001 같은 값이 생기면
    -- 최저가 비교와 GROUP BY amount가 조용히 어긋난다.
    -- 미판매/매진은 NULL. 0은 파싱 실패이므로 저장 자체를 막는다.
    amount         INTEGER CHECK (amount IS NULL OR amount > 0),

    pair_date      TEXT,                      -- RT availability: 상대편 출발일
    itinerary_key  TEXT,                      -- RT availability: 같은 실제 조회 세트
    extras         TEXT CHECK (extras IS NULL OR json_valid(extras)),

    CHECK (trip_type != 'OW' OR (pair_date IS NULL AND itinerary_key IS NULL)),
    CHECK (trip_type  = 'OW' OR price_kind = 'calendar' OR pair_date IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_obs_natural ON price_obs(
    carrier, origin, destination, travel_date,
    trip_type, point_of_sale, currency, price_kind, observed_at
);
CREATE INDEX IF NOT EXISTS idx_obs_capture   ON price_obs(capture_id);
CREATE INDEX IF NOT EXISTS idx_obs_observed  ON price_obs(observed_at);
CREATE INDEX IF NOT EXISTS idx_obs_itinerary ON price_obs(itinerary_key) WHERE itinerary_key IS NOT NULL;

CREATE TRIGGER IF NOT EXISTS price_obs_no_update
BEFORE UPDATE ON price_obs
BEGIN
    SELECT RAISE(ABORT, 'price_obs is append-only: UPDATE 금지');
END;

CREATE TRIGGER IF NOT EXISTS price_obs_no_delete
BEFORE DELETE ON price_obs
BEGIN
    SELECT RAISE(ABORT, 'price_obs is append-only: DELETE 금지');
END;

-- 자연키별 최신 1행. append-only 테이블을 그냥 읽으면 재파싱분까지 겹쳐
-- 보이므로, 읽는 쪽은 기본적으로 이 뷰를 쓴다.
CREATE VIEW IF NOT EXISTS price_obs_latest AS
SELECT * FROM price_obs
WHERE obs_id IN (
    SELECT max(obs_id) FROM price_obs
    GROUP BY carrier, origin, destination, travel_date,
             trip_type, point_of_sale, currency, price_kind
);

-- 화면에 보일 가격. 최신 관측 중 항공사가 지금 파는 노선(가장 최근 route_offer에
-- 있고 수집에서 빼지 않은 것)만 남긴다. 단항했거나 수집에서 뺀 노선은 더 묻지 않아
-- 마지막 가격이 price_obs_latest에 영영 남기 때문이다. 노선표는 한국→일본만 담으므로
-- 오는 편은 뒤집어 맞춘다. 노선 조사 이력이 없는 항공사는 거르지 않는다.
CREATE VIEW IF NOT EXISTS price_obs_on_sale AS
WITH offer AS (
    SELECT carrier, origin, destination, excluded FROM route_offer
    WHERE (carrier, run_id) IN (
        SELECT carrier, run_id FROM route_offer
        WHERE offer_id IN (SELECT max(offer_id) FROM route_offer GROUP BY carrier)
    )
)
SELECT * FROM price_obs_latest
WHERE carrier NOT IN (SELECT carrier FROM offer)
   OR (carrier, origin, destination) IN (
        SELECT carrier, origin, destination FROM offer WHERE excluded = 0
        UNION
        SELECT carrier, destination, origin FROM offer WHERE excluded = 0
   );

-- ===========================================================================
-- 3층 마스터: route_snapshot — 운항 노선 관측
-- ===========================================================================
-- "이 노선이 실제로 팔리고 있는가"를 관측한 사실. 추측한 노선표가 아니라
-- capture에서 나온 결과만 적는다. 관측이므로 갱신하지 않고 계속 쌓는다.
CREATE TABLE IF NOT EXISTS route_snapshot (
    snapshot_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_at      TEXT NOT NULL,
    capture_id       TEXT NOT NULL REFERENCES raw_capture(capture_id),
    carrier          TEXT NOT NULL,
    origin           TEXT NOT NULL REFERENCES airport(iata),
    destination      TEXT NOT NULL REFERENCES airport(iata),
    is_operating     INTEGER NOT NULL CHECK (is_operating IN (0, 1)),
    first_travel_date TEXT,                   -- 가격이 관측된 가장 이른 여행일
    last_travel_date  TEXT,
    n_dates          INTEGER NOT NULL,        -- 파싱된 여행일 수
    n_priced         INTEGER NOT NULL,        -- 그중 amount NOT NULL
    extras           TEXT CHECK (extras IS NULL OR json_valid(extras))
);

CREATE INDEX IF NOT EXISTS idx_route_snap ON route_snapshot(carrier, origin, destination, observed_at);

-- ===========================================================================
-- 3층 마스터: route_offer — 항공사가 제시한 노선 조사
-- ===========================================================================
-- 수집 실행마다 항공사 예약 화면/API가 파는 한국→일본 왕복 노선 전체를 남긴다.
-- 같은 run_id 묶음이 그날의 노선표다. 직전 묶음과 비교해 새로 생기거나 사라진
-- 노선을 알아낸다. excluded=1은 routes.toml 제외 정책에 걸려 수집하지 않은 노선.
-- 관측이므로 갱신·삭제하지 않는다.
CREATE TABLE IF NOT EXISTS route_offer (
    offer_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    carrier     TEXT NOT NULL,
    origin      TEXT NOT NULL REFERENCES airport(iata),
    destination TEXT NOT NULL REFERENCES airport(iata),
    excluded    INTEGER NOT NULL CHECK (excluded IN (0, 1)),
    UNIQUE (run_id, carrier, origin, destination)
);

CREATE INDEX IF NOT EXISTS idx_route_offer ON route_offer(carrier, run_id);

CREATE TRIGGER IF NOT EXISTS route_offer_no_update
BEFORE UPDATE ON route_offer
BEGIN
    SELECT RAISE(ABORT, 'route_offer is append-only');
END;

CREATE TRIGGER IF NOT EXISTS route_offer_no_delete
BEFORE DELETE ON route_offer
BEGIN
    SELECT RAISE(ABORT, 'route_offer is append-only');
END;

-- ===========================================================================
-- 3층 마스터: fare_override — 뉴스레터 특가 수동 입력 (soft delete)
-- ===========================================================================
-- 사람이 손으로 넣는 값이라 틀릴 수 있다. 그래서 여기만 UPDATE/DELETE를
-- 막지 않고, 무르는 방법으로 deleted_at을 쓴다(하드 삭제 대신 soft delete).
-- 자연키 축은 price_obs와 같게 맞춘다. price_kind='manual'로 구분한다.
CREATE TABLE IF NOT EXISTS fare_override (
    override_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at     TEXT NOT NULL,
    source         TEXT NOT NULL,             -- 출처. 뉴스레터 이름/URL
    note           TEXT,

    carrier        TEXT NOT NULL,
    origin         TEXT NOT NULL REFERENCES airport(iata),
    destination    TEXT NOT NULL REFERENCES airport(iata),
    travel_date    TEXT NOT NULL,
    trip_type      TEXT NOT NULL CHECK (trip_type IN ('OW', 'RT_OUT', 'RT_IN')),
    point_of_sale  TEXT NOT NULL,
    currency       TEXT NOT NULL CHECK (length(currency) = 3),
    price_kind     TEXT NOT NULL DEFAULT 'manual' CHECK (price_kind = 'manual'),
    amount         INTEGER CHECK (amount IS NULL OR amount > 0),

    pair_date      TEXT,
    valid_from     TEXT,                      -- 특가 판매 기간
    valid_to       TEXT,

    deleted_at     TEXT,                      -- soft delete
    deleted_reason TEXT,

    CHECK (deleted_at IS NULL OR deleted_reason IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_override_live ON fare_override(
    carrier, origin, destination, travel_date
) WHERE deleted_at IS NULL;

CREATE VIEW IF NOT EXISTS fare_override_live AS
SELECT * FROM fare_override WHERE deleted_at IS NULL;

-- ===========================================================================
-- 마이그레이션 기록. 컬럼 추가만 허용.
-- ===========================================================================
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL,
    note       TEXT
);
