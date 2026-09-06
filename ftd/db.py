"""SQLite 접근. 단일 writer(flock), 스키마 적용, 미완 capture 마감.

price_obs는 append-only다. UPDATE/DELETE는 스키마의 트리거가 막는다.
capture는 마감(finished_at/status)이 필요하므로 UPDATE를 허용한다.
"""

from __future__ import annotations

import fcntl
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "prices.db"
SCHEMA = ROOT / "schema.sql"


def utc_now() -> str:
    """UTC ISO8601. 모든 시각 컬럼은 이 형식만 쓴다."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id() -> str:
    return str(uuid.uuid4())


class AlreadyRunning(RuntimeError):
    """다른 collect.py가 이미 돌고 있다."""


class SingleWriterLock:
    """flock 기반 단일 writer 보장. 비블로킹 — 겹치면 즉시 죽는다."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "w")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            self._fh.close()
            self._fh = None
            raise AlreadyRunning(f"다른 프로세스가 {self.path}를 잡고 있다") from e
        self._fh.write(str(datetime.now(UTC)))
        self._fh.flush()
        return self

    def __exit__(self, *exc):
        if self._fh is not None:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None
        return False


def connect(db_path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA.read_text())
    return conn


def abandon_stale_captures(conn: sqlite3.Connection, current_run_id: str) -> int:
    """이전 run에서 마감되지 않은 capture를 ABANDONED로 닫는다.

    finished_at IS NULL = 프로세스가 중간에 죽었다는 뜻. 그 capture에 딸린
    price_obs 행은 지우지 않는다(append-only). 대신 capture가 미완으로
    표시되므로 Step 2에서 신뢰도 판단에 쓸 수 있다.
    """
    cur = conn.execute(
        """
        UPDATE capture
           SET status = 'ABANDONED',
               finished_at = ?,
               error = COALESCE(error, 'run이 마감하지 못함 (프로세스 중단 추정)')
         WHERE finished_at IS NULL
           AND run_id != ?
        """,
        (utc_now(), current_run_id),
    )
    return cur.rowcount


def open_capture(conn: sqlite3.Connection, **fields) -> str:
    fields.setdefault("capture_id", new_id())
    fields.setdefault("started_at", utc_now())
    fields.setdefault("status", "RUNNING")
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    conn.execute(f"INSERT INTO capture ({cols}) VALUES ({marks})", tuple(fields.values()))
    return fields["capture_id"]


def close_capture(conn: sqlite3.Connection, capture_id: str, status: str, **fields) -> None:
    fields["status"] = status
    fields["finished_at"] = utc_now()
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(
        f"UPDATE capture SET {sets} WHERE capture_id = ?",
        (*fields.values(), capture_id),
    )


def insert_observations(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """price_obs에 append. UPDATE/DELETE는 하지 않는다."""
    if not rows:
        return 0
    cols = ["capture_id", "observed_at", "origin", "dest", "dep_date",
            "price", "currency", "pos_country", "trip_type"]
    conn.executemany(
        f"INSERT INTO price_obs ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
        [tuple(r[c] for c in cols) for r in rows],
    )
    return len(rows)
