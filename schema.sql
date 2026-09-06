-- flymetothedeal Step 1 스키마
--
-- AGENTS.md 절대규칙 2: price_obs는 append-only.
-- UPDATE/DELETE는 주석이 아니라 트리거로 막는다. 마이그레이션은 컬럼 추가만.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- capture: fli 호출 1회 = 1행. 관측의 출처와 건강 상태를 기록한다.
-- price_obs와 달리 append-only가 아니다 (finished_at/status를 마감해야 하므로).
CREATE TABLE IF NOT EXISTS capture (
    capture_id        TEXT    PRIMARY KEY,          -- uuid4
    run_id            TEXT    NOT NULL,             -- collect.py 실행 1회
    started_at        TEXT    NOT NULL,             -- UTC ISO8601
    finished_at       TEXT,                         -- NULL = 미완. 다음 run이 ABANDONED로 마감
    status            TEXT    NOT NULL,             -- RUNNING|OK|EMPTY|ERROR|ABANDONED

    -- 요청한 것 (우리가 의도한 값)
    req_origin        TEXT    NOT NULL,
    req_dest          TEXT    NOT NULL,
    req_from_date     TEXT    NOT NULL,             -- 요청한 검색 시작일. dep_date와 절대 혼동 금지
    req_to_date       TEXT    NOT NULL,
    horizon_days      INTEGER NOT NULL,

    -- 와이어에 실제로 실린 것 (alias 치환 탐지용). req와 다르면 raise.
    wire_origin       TEXT,
    wire_dest         TEXT,

    -- 명시적으로 고정한 로케일/통화. 기본값 사용 금지.
    trip_type         TEXT    NOT NULL,
    currency          TEXT    NOT NULL,
    pos_country       TEXT    NOT NULL,
    pos_language      TEXT    NOT NULL,

    -- canary
    n_rows            INTEGER,                      -- 파싱된 날짜 행 수
    n_priced          INTEGER,                      -- 그중 price NOT NULL
    n_dropped_airport INTEGER,                      -- 미등록 공항 때문에 드롭된 행

    endpoint          TEXT    NOT NULL,
    http_status       INTEGER,
    raw_path          TEXT,                         -- 원본 응답 파일
    raw_bytes         INTEGER,
    fli_version       TEXT    NOT NULL,
    error             TEXT
);

CREATE INDEX IF NOT EXISTS idx_capture_run     ON capture(run_id);
CREATE INDEX IF NOT EXISTS idx_capture_open    ON capture(finished_at) WHERE finished_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_capture_route   ON capture(req_origin, req_dest, started_at);

-- price_obs: APPEND-ONLY. 관측 사실만 쌓는다. 해석은 Step 2에서.
CREATE TABLE IF NOT EXISTS price_obs (
    obs_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    capture_id   TEXT    NOT NULL REFERENCES capture(capture_id),
    observed_at  TEXT    NOT NULL,                  -- UTC ISO8601. 관측 시각
    origin       TEXT    NOT NULL,
    dest         TEXT    NOT NULL,
    dep_date     TEXT    NOT NULL,                  -- 응답에 실린 출발일. 요청값 아님
    price        REAL,                              -- NULL 허용: Google이 가격을 안 준 날
    currency     TEXT    NOT NULL,
    pos_country  TEXT    NOT NULL,
    trip_type    TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_obs_route_date ON price_obs(origin, dest, dep_date);
CREATE INDEX IF NOT EXISTS idx_obs_capture    ON price_obs(capture_id);
CREATE INDEX IF NOT EXISTS idx_obs_observed   ON price_obs(observed_at);

-- append-only 강제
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

-- 마이그레이션 기록. 컬럼 추가만 허용.
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL,
    note       TEXT
);
