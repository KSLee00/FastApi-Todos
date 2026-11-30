import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import sqlite3                                    # v8 까지의 SQLite 데이터를 PostgreSQL 로 옮길 때만 쓴다
import sys
import threading
from collections.abc import Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from time import perf_counter                     # datetime 의 time 과 이름이 겹치지 않게 함수만 가져온다
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

import psycopg
from fastapi import Cookie, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from prometheus_fastapi_instrumentator import Instrumentator
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

APP_VERSION = "9.0.0"                            # 화면 배지와 /version 이 함께 쓰는 단일 출처
ENCODING = "utf-8"

BASE_DIR = Path(__file__).resolve().parent       # main.py 가 있는 폴더
INDEX_FILE = BASE_DIR / "templates" / "index.html"

# v9 부터 모든 데이터는 PostgreSQL 에 저장한다.
# 접속 정보 — 비워 두면 PostgreSQL 표준 환경 변수(PGHOST · PGUSER · PGPASSWORD · PGDATABASE)를 쓴다.
#   docker-compose.yml 은 PG* 변수로 넘기고, 단위 테스트는 TEST_DATABASE_URL 을 여기에 넣는다.
DATABASE_URL = os.environ.get("DATABASE_URL", "")
DB_POOL_SIZE = int(os.environ.get("DB_POOL_SIZE", "10"))   # 앱 하나가 동시에 여는 최대 연결 수

# 예전 저장소 — PostgreSQL 이 비어 있을 때 서버가 뜨면서 한 번만 옮겨 담고, 다시 옮기지 않도록 이름을 바꿔 둔다
#   v5~v8: SQLite 파일 (Docker 볼륨 todo_data 의 todos.db)
#   v1~v4: JSON 파일 — fastapi-app/todo.json 은 빈 목록([])으로 레포에 남겨 둔다 (앞에 있는 것이 우선)
DATA_DIR = Path(os.environ.get("TODO_DATA_DIR", BASE_DIR / "data"))
SQLITE_FILE = DATA_DIR / "todos.db"
LEGACY_FILES = [DATA_DIR / "todo.json", BASE_DIR / "todo.json"]

# "오늘"의 기준 — 컨테이너 기본 시간대는 UTC 라서 그대로 쓰면 반복·통계가 오전 9시에 바뀐다
APP_TZ = ZoneInfo(os.environ.get("APP_TZ", "Asia/Seoul"))

# v5 까지 만든 할 일(주인 없음)을 가져갈 아이디. 비워 두면 아무도 가져가지 않는다.
# "첫 가입자"로 정하지 않는 이유: 배포 직후 통합 테스트의 일회용 계정이 먼저 가입하면 기존 데이터를 가져간 뒤 함께 지워진다.
LEGACY_OWNER = os.environ.get("LEGACY_OWNER", "").strip()
# HTTPS 로 서비스할 때만 1 — 1 이면 쿠키가 HTTPS 에서만 전송된다
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0") == "1"
# API 문서(/docs, /redoc, /openapi.json) — 엔드포인트 목록이 그대로 드러나므로 기본은 끈다
ENABLE_DOCS = os.environ.get("ENABLE_DOCS", "0") == "1"

MAX_SUBTASKS = 20
MAX_TAGS = 5
STATS_DAYS = 7                                   # 통계 막대에 보여 줄 최근 일수
POMODORO_SECONDS = 25 * 60                       # 포모도로 한 번 = 25분 집중
MAX_FOCUS_SECONDS = 4 * 3600                     # 자유 모드에서 정지를 잊어도 4시간까지만 센다

SESSION_COOKIE = "todo_session"
LOGIN_REQUIRED = "로그인이 필요합니다."
LOGIN_FAILED = "아이디 또는 비밀번호가 올바르지 않습니다."
SESSION_DAYS = 7
MAX_FAILED_LOGINS = 5                            # 연속으로 틀리면
LOCK_MINUTES = 5                                 # 이만큼 로그인을 막는다
LOGIN_LOCKED = f"로그인 시도가 너무 많습니다. {LOCK_MINUTES}분 뒤 다시 시도해 주세요."
SCRYPT_N = 2 ** 15                               # 비밀번호 해시 비용 (테스트에서는 낮춰서 빠르게 돌린다)

log = logging.getLogger("uvicorn.error")         # 서버 시작 메시지와 같은 곳에 남긴다 (데이터 옮겨 담기 결과)


def today() -> date:
    return datetime.now(APP_TZ).date()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------- 데이터 모델 ----------

Tag = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]
Repeat = Literal["none", "daily", "weekly"]
Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=20,
                                            pattern=r"^[A-Za-z0-9_]+$")]


class Subtask(BaseModel):                        # 할 일 안의 작은 단계
    model_config = ConfigDict(str_strip_whitespace=True)   # "   " 같은 공백 제목은 빈 제목으로 보고 거부

    title: str = Field(min_length=1, max_length=100)
    done: bool = False


class TodoIn(BaseModel):                         # 클라이언트가 보내는 데이터 (id 없음)
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=100)
    description: str = Field("", max_length=500)
    completed: bool = False
    due_date: date | None = None                 # 마감일 (YYYY-MM-DD), 없으면 null
    progress: int = Field(0, ge=0, le=100)       # 진행도 (0~100%), 기존 데이터는 0%로 읽힌다
    subtasks: list[Subtask] = Field(default_factory=list, max_length=MAX_SUBTASKS)
    tags: list[Tag] = Field(default_factory=list, max_length=MAX_TAGS)
    repeat: Repeat = "none"                      # 완료해도 다음 날(daily)·다음 주(weekly)에 다시 미완료로

    @model_validator(mode="after")
    def normalize(self) -> "TodoIn":
        # 하위 작업이 있으면 진행도는 체크한 비율로 서버가 정한다 (클라이언트가 보낸 값은 무시)
        if self.subtasks:
            done = sum(s.done for s in self.subtasks)
            self.progress = round(done / len(self.subtasks) * 100)
        elif self.completed:                     # 하위 작업이 없으면 완료 = 100% (화면에서 체크할 때와 같게)
            self.progress = 100
        # 태그는 대소문자만 다른 중복을 없애고 처음 입력한 순서를 지킨다
        unique: dict[str, str] = {}
        for tag in self.tags:
            unique.setdefault(tag.casefold(), tag)
        self.tags = list(unique.values())
        return self


class TodoItem(TodoIn):                          # 서버가 돌려주는 데이터 (id 있음)
    id: int
    completed_on: date | None = None             # 마지막으로 완료한 날 — 반복 초기화에 쓴다 (클라이언트가 보내도 무시)
    study_seconds: int = 0                       # 이 할 일에 집중한 시간 합계 (서버가 계산, 클라이언트가 보내도 무시)


class DayCount(BaseModel):
    date: date
    count: int
    study_seconds: int = 0                       # 그날 집중한 시간 (초)


class Stats(BaseModel):
    today: date
    streak: int                                  # 오늘(또는 어제)까지 하루도 빠짐없이 완료한 날 수
    recent: list[DayCount]                       # 최근 STATS_DAYS 일의 날짜별 완료 개수 (오래된 날 → 오늘)
    recent_total: int
    total: int                                   # 지금까지 완료한 횟수
    study_today_seconds: int = 0                 # 오늘 집중한 시간
    study_recent_seconds: int = 0                # 최근 STATS_DAYS 일 동안 집중한 시간
    study_total_seconds: int = 0                 # 지금까지 집중한 시간


TimerMode = Literal["pomodoro", "free"]


class TimerStart(BaseModel):
    mode: TimerMode = "pomodoro"                 # pomodoro: 25분 뒤 자동으로 끝남 / free: 직접 정지 (최대 4시간)


class Timer(BaseModel):                          # 지금 돌아가는 집중 타이머 (사용자마다 하나)
    running: bool
    todo_id: int | None = None
    title: str | None = None
    mode: TimerMode | None = None
    started_at: datetime | None = None
    planned_seconds: int | None = None           # 이 시간이 지나면 저절로 끝난다
    elapsed_seconds: int = 0


class TimerStopped(BaseModel):
    recorded_seconds: int                        # 이번에 기록된 집중 시간


class CalendarItem(BaseModel):                   # 달력 칸에 표시할 할 일 하나
    id: int
    title: str
    completed: bool
    repeat: Repeat
    projected: bool                              # 반복 할 일의 "다음 예정일" — 실제 마감일이 아니라 미리 보여 주는 날
    overdue: bool                                # 마감이 지났는데 아직 미완료


class CalendarDay(BaseModel):
    date: date
    items: list[CalendarItem]
    completed: int                               # 그날 완료한 횟수 (학습 통계와 같은 기록)
    study_seconds: int = 0                       # 그날 집중한 시간 (초)


class Calendar(BaseModel):
    month: str                                   # "YYYY-MM"
    today: date
    days: list[CalendarDay]                      # 그 달 1일부터 말일까지 하루씩


class SignupIn(BaseModel):
    username: Username                           # 영문·숫자·_ 3~20자
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    # 로그인은 형식 검사를 느슨하게 — 틀린 형식도 422 가 아니라 똑같이 401 로 답해 단서를 주지 않는다
    username: str = Field(max_length=100)
    password: str = Field(max_length=128)


class User(BaseModel):
    id: int
    username: str


# ---------- PostgreSQL ----------

# 날짜는 DATE, 시각은 TIMESTAMPTZ, 목록은 JSONB — 문자열로 저장하던 SQLite 와 달리 DB 가 형식을 검사한다.
# 외래 키(REFERENCES ... ON DELETE CASCADE): 계정을 지우면 그 사람의 할 일·기록·세션을 DB 가 함께 지운다.
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            BIGINT      GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    username      TEXT        NOT NULL,
    password_hash TEXT        NOT NULL,                 -- scrypt 해시 (비밀번호 원문은 저장하지 않는다)
    failed_logins INTEGER     NOT NULL DEFAULT 0,
    locked_until  TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL
);
-- 대소문자만 다른 아이디는 같은 아이디 (동시에 가입해도 DB 가 하나만 받아 준다)
CREATE UNIQUE INDEX IF NOT EXISTS users_username_key ON users (lower(username));

-- 로그인 세션: 쿠키에 담긴 토큰의 SHA-256 만 저장한다 (DB 가 새도 바로 로그인할 수는 없다)
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT        PRIMARY KEY,
    user_id    BIGINT      NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS todos (
    id           BIGINT  GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,   -- 지운 id 를 다시 쓰지 않는다
    user_id      BIGINT  REFERENCES users (id) ON DELETE CASCADE,        -- NULL = v5 까지의 주인 없는 할 일
    title        TEXT    NOT NULL,
    description  TEXT    NOT NULL DEFAULT '',
    completed    BOOLEAN NOT NULL DEFAULT FALSE,
    due_date     DATE,
    progress     INTEGER NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 100),
    subtasks     JSONB   NOT NULL DEFAULT '[]',
    tags         JSONB   NOT NULL DEFAULT '[]',
    repeat       TEXT    NOT NULL DEFAULT 'none' CHECK (repeat IN ('none', 'daily', 'weekly')),
    completed_on DATE
);

-- 완료 기록: 할 일을 지우거나 반복으로 초기화해도 통계는 남는다 (그래서 todo_id 에는 외래 키를 걸지 않는다)
CREATE TABLE IF NOT EXISTS completions (
    id           BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    user_id      BIGINT REFERENCES users (id) ON DELETE CASCADE,
    todo_id      BIGINT NOT NULL,
    title        TEXT   NOT NULL,
    completed_on DATE   NOT NULL
);

-- 집중 타이머 기록: 할 일을 지워도 공부 시간 통계는 남는다
CREATE TABLE IF NOT EXISTS study_logs (
    id              BIGINT      GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    user_id         BIGINT      NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    todo_id         BIGINT      NOT NULL,
    title           TEXT        NOT NULL,
    mode            TEXT        NOT NULL CHECK (mode IN ('pomodoro', 'free')),
    started_at      TIMESTAMPTZ NOT NULL,
    planned_seconds INTEGER     NOT NULL,              -- 이 시간이 지나면 그 시각에 끝난 것으로 본다
    ended_at        TIMESTAMPTZ                        -- NULL = 실행 중
);
-- 실행 중인 타이머는 사용자마다 하나 — 코드에 실수가 있어도 DB 가 두 번째를 거부한다
CREATE UNIQUE INDEX IF NOT EXISTS study_logs_one_running ON study_logs (user_id) WHERE ended_at IS NULL;

CREATE INDEX IF NOT EXISTS todos_by_user ON todos (user_id);
CREATE INDEX IF NOT EXISTS completions_by_user_day ON completions (user_id, completed_on);
CREATE INDEX IF NOT EXISTS study_logs_by_user ON study_logs (user_id, ended_at);
CREATE INDEX IF NOT EXISTS sessions_by_user ON sessions (user_id);
"""

TABLES = ("users", "sessions", "todos", "completions", "study_logs")
COLUMNS = ("title", "description", "completed", "due_date", "progress",
           "subtasks", "tags", "repeat", "completed_on")

# 트랜잭션 잠금(advisory lock) 번호 — 트랜잭션이 끝나면(COMMIT·ROLLBACK) 저절로 풀린다
SETUP_LOCK = 0                                   # (0, 0) 테이블 만들기 · (0, 1) 예전 데이터 옮겨 담기
USER_LOCK = 1                                    # (1, 사용자 id) 한 사용자의 쓰기 요청을 한 번에 하나씩

Row = dict[str, Any]
_pool: dict[str, ConnectionPool] = {}            # 연결 풀 — 처음 쓸 때 만든다 (import 만 해서는 DB 에 접속하지 않는다)
_pool_lock = threading.Lock()


def get_pool() -> ConnectionPool:
    # 요청마다 새로 접속하면 느리므로 연결을 몇 개 열어 두고 돌려 쓴다
    if "main" not in _pool:
        with _pool_lock:
            if "main" not in _pool:
                pool = ConnectionPool(
                    DATABASE_URL, min_size=1, max_size=DB_POOL_SIZE, timeout=10, name="todo", open=True,
                    # 행을 dict 로 받는다 · 시각은 UTC 로 주고받는다 (화면에 보일 때만 APP_TZ 로 바꾼다)
                    kwargs={"row_factory": dict_row, "options": "-c TimeZone=UTC"},
                    check=ConnectionPool.check_connection,   # DB 가 재시작돼 끊긴 연결은 버리고 새로 연다
                )
                with pool.connection() as conn:   # 앱이 여러 개 동시에 떠도 테이블은 하나만 만들게 잠근다
                    conn.execute("SELECT pg_advisory_xact_lock(%s, 0)", (SETUP_LOCK,))
                    conn.execute(SCHEMA)
                _pool["main"] = pool
    return _pool["main"]


def close_pool() -> None:
    pool = _pool.pop("main", None)
    if pool is not None:
        pool.close()


_forked_pools: list[ConnectionPool] = []         # 복제된 프로세스가 물려받은 풀 — 닫지도 버리지도 않고 묻어 둔다


def forget_pool_after_fork() -> None:
    # 프로세스를 복제(fork)하면 부모의 DB 연결(소켓)까지 복제된다 — 둘이 같은 연결로 말하면 응답이 뒤섞인다.
    # 복제된 쪽은 부모의 풀을 쓰지 않고 처음 쓸 때 새로 연다. 닫으면(또는 정리되면) 부모의 연결까지 끊기므로
    # 참조를 남겨 둔다. (뮤테이션 테스트 도구 mutmut 이 뮤턴트마다 fork 해서 테스트를 돌린다)
    if "main" in _pool:
        _forked_pools.append(_pool.pop("main"))


if hasattr(os, "register_at_fork"):              # Windows 에는 fork 가 없다
    os.register_at_fork(after_in_child=forget_pool_after_fork)


@contextmanager
def transaction(lock_user: int | None = None) -> Iterator[psycopg.Connection]:
    # 블록이 정상으로 끝나면 COMMIT, 예외(404 등)가 나면 하던 변경을 모두 ROLLBACK — 연결은 풀로 돌아간다
    # lock_user: 그 사용자의 쓰기 요청을 한 번에 하나씩 처리한다 (읽기 → 판단 → 쓰기 사이에 다른 요청이 끼지 않게)
    #   SQLite 는 DB 전체를 잠가서 다른 사용자도 기다렸지만, 이제는 같은 사용자의 요청끼리만 기다린다.
    # 잠그지 않는 읽기(로그인 확인·통계)는 다른 요청이 쓰는 중에도 마지막으로 저장된 상태를 바로 읽는다 (MVCC)
    # 잠금은 짧게 — 비밀번호 해시처럼 오래 걸리는 계산은 트랜잭션 밖에서 한다
    #   (v7.0.0 부하 테스트에서 잠금을 잡은 채 해시를 계산해 "database is locked" 500 오류가 났다)
    with get_pool().connection() as conn:
        if lock_user is not None:
            conn.execute("SELECT pg_advisory_xact_lock(%s, %s::int)", (USER_LOCK, lock_user))
        yield conn


def lock_setup(conn: psycopg.Connection) -> None:
    # 예전 데이터 옮겨 담기는 앱이 여러 개 동시에 떠도 한 번만
    conn.execute("SELECT pg_advisory_xact_lock(%s, 1)", (SETUP_LOCK,))


def sync_ids(conn: psycopg.Connection, table: str) -> None:
    # id 를 직접 넣으면 자동 번호가 따라오지 않는다 → 다음 번호를 가장 큰 id 뒤로 맞춘다 (비어 있으면 그대로)
    conn.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), MAX(id)) FROM {table} "
                 "HAVING MAX(id) IS NOT NULL")


def to_row(todo: TodoItem) -> tuple:
    return (
        todo.title, todo.description, todo.completed, todo.due_date, todo.progress,
        Jsonb([s.model_dump() for s in todo.subtasks]), Jsonb(todo.tags),
        todo.repeat, todo.completed_on,
    )


def from_row(row: Row) -> TodoItem:
    data = dict(row)
    data.pop("user_id", None)                    # 소유자는 응답에 넣지 않는다
    return TodoItem(**data)


def insert(conn: psycopg.Connection, todo: TodoItem, user_id: int | None, keep_id: bool = False) -> int:
    values = ", ".join(["%s"] * len(COLUMNS))
    if keep_id:                                  # 옮겨 담기·테스트용: 원래 id 를 그대로 쓴다 (끝나면 sync_ids)
        conn.execute(f"INSERT INTO todos (id, user_id, {', '.join(COLUMNS)}) VALUES (%s, %s, {values})",
                     (todo.id, user_id, *to_row(todo)))
        return todo.id
    row = conn.execute(f"INSERT INTO todos (user_id, {', '.join(COLUMNS)}) VALUES (%s, {values}) RETURNING id",
                       (user_id, *to_row(todo))).fetchone()
    return row["id"]


def fetch(conn: psycopg.Connection, todo_id: int, user_id: int) -> TodoItem:
    # 다른 사람의 할 일도 "없는 할 일"과 똑같이 404 — 그 id 가 있는지조차 알려 주지 않는다
    row = conn.execute("SELECT * FROM todos WHERE id = %s AND user_id = %s", (todo_id, user_id)).fetchone()
    if row is None:
        raise HTTPException(404, "To-Do item not found")
    return from_row(row)


def load_todos() -> list[TodoItem]:
    # 모든 사람의 할 일 — 테스트에서 DB 에 저장된 값을 확인할 때 쓴다
    with transaction() as conn:
        return [from_row(r) for r in conn.execute("SELECT * FROM todos ORDER BY id")]


def save_todos(todos: list[TodoItem], user_id: int | None = None) -> None:
    # 전체를 통째로 바꾼다 — 테스트 준비에서만 쓴다
    with transaction() as conn:
        conn.execute("DELETE FROM todos")
        for todo in todos:
            insert(conn, todo, user_id, keep_id=True)
        sync_ids(conn, "todos")


def database_in_use(conn: psycopg.Connection) -> bool:
    return conn.execute("SELECT EXISTS (SELECT 1 FROM users) OR EXISTS (SELECT 1 FROM todos) AS used"
                        ).fetchone()["used"]


def migrate_legacy_json() -> int:
    # DB 가 비어 있고 v4 의 todo.json 이 있으면 옮겨 담고, 다시 옮기지 않도록 이름을 바꿔 둔다
    # 옮겨 온 할 일은 주인 없음(NULL) — LEGACY_OWNER 계정이 가입·로그인할 때 가져간다
    source = next((f for f in LEGACY_FILES if f.exists()), None)
    if source is None:
        return 0
    with transaction() as conn:
        lock_setup(conn)
        if conn.execute("SELECT EXISTS (SELECT 1 FROM todos) AS used").fetchone()["used"]:
            return 0
        todos = [TodoItem(**t) for t in json.loads(source.read_text(encoding=ENCODING))]
        for todo in todos:
            insert(conn, todo, None, keep_id=True)
        sync_ids(conn, "todos")
    if not todos:                                # 빈 초기 데이터(레포의 todo.json)는 그대로 둔다 — git 에서 지워진 것처럼 보이지 않게
        return 0
    rename_migrated(source)
    return len(todos)


def rename_migrated(source: Path) -> None:
    try:
        source.rename(source.with_name(source.name + ".migrated"))
    except OSError:                              # 읽기 전용 위치여도 DB 가 차 있으니 다음엔 건너뛴다
        pass


# ---------- v8 SQLite → PostgreSQL 옮겨 담기 ----------

def read_sqlite(path: Path) -> dict[str, list[Row]]:
    # 테이블이 없는 옛 버전(v5 는 users 가 없다)도 읽을 수 있게, 있는 테이블만 읽는다
    with closing(sqlite3.connect(path)) as src:
        src.row_factory = sqlite3.Row
        found = {r["name"] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        return {table: [dict(r) for r in src.execute(f"SELECT * FROM {table} ORDER BY rowid")] if table in found else []
                for table in TABLES}


def parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None   # SQLite 에는 ISO 문자열(UTC)로 저장돼 있다


def parse_day(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def copy_sqlite(conn: psycopg.Connection, data: dict[str, list[Row]]) -> dict[str, int]:
    # 옮긴 행 수를 테이블별로 돌려준다
    users = {u["id"] for u in data["users"]}

    def owned(row: Row, nullable: bool) -> bool:
        # 주인이 없는 계정의 행(지워진 계정의 찌꺼기)은 외래 키에 걸리므로 옮기지 않는다
        owner = row.get("user_id")
        return owner in users or (nullable and owner is None)

    rows = {
        "users": data["users"],
        "sessions": [r for r in data["sessions"] if owned(r, False)],   # 세션도 옮겨서 로그인이 풀리지 않게
        "todos": [r for r in data["todos"] if owned(r, True)],          # NULL = v5 까지의 주인 없는 할 일
        "completions": [r for r in data["completions"] if owned(r, True)],
        "study_logs": [r for r in data["study_logs"] if owned(r, False)],
    }
    for u in rows["users"]:
        conn.execute("""INSERT INTO users (id, username, password_hash, failed_logins, locked_until, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s)""",
                     (u["id"], u["username"], u["password_hash"], u["failed_logins"],
                      parse_time(u["locked_until"]), parse_time(u["created_at"])))
    for s in rows["sessions"]:
        conn.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
                     (s["token_hash"], s["user_id"], parse_time(s["expires_at"])))
    for t in rows["todos"]:
        fields = {k: v for k, v in t.items() if k != "user_id"}
        todo = TodoItem(**{**fields, "completed": bool(t["completed"]),
                           "subtasks": json.loads(t["subtasks"]), "tags": json.loads(t["tags"])})
        insert(conn, todo, t.get("user_id"), keep_id=True)
    for c in rows["completions"]:
        conn.execute("INSERT INTO completions (user_id, todo_id, title, completed_on) VALUES (%s, %s, %s, %s)",
                     (c.get("user_id"), c["todo_id"], c["title"], parse_day(c["completed_on"])))
    for s in rows["study_logs"]:
        conn.execute("""INSERT INTO study_logs (user_id, todo_id, title, mode, started_at, planned_seconds, ended_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                     (s["user_id"], s["todo_id"], s["title"], s["mode"], parse_time(s["started_at"]),
                      s["planned_seconds"], parse_time(s["ended_at"])))
    for table in ("users", "todos"):             # 원래 id 를 그대로 옮긴 테이블
        sync_ids(conn, table)
    return {table: len(r) for table, r in rows.items()}


def migrate_sqlite() -> int:
    # v8 까지의 SQLite DB 가 남아 있고 PostgreSQL 이 비어 있으면 모두 옮긴다 — 아이디·비밀번호·세션까지 그대로
    # 하나라도 실패하면 아무것도 옮기지 않는다 (한 트랜잭션) → 고치고 다시 띄우면 처음부터 다시 옮긴다
    if not SQLITE_FILE.exists():
        return 0
    with transaction() as conn:
        lock_setup(conn)
        if database_in_use(conn):                # 이미 옮겼거나 새로 쓰기 시작한 DB 는 건드리지 않는다
            return 0
        copied = copy_sqlite(conn, read_sqlite(SQLITE_FILE))
    rename_migrated(SQLITE_FILE)
    log.info("SQLite → PostgreSQL: 사용자 %d명, 할 일 %d개, 완료 기록 %d개, 집중 기록 %d개를 옮겼습니다.",
             copied["users"], copied["todos"], copied["completions"], copied["study_logs"])
    return copied["todos"]


# ---------- 계정 · 로그인 ----------

def hash_password(password: str) -> str:
    # scrypt: 파이썬 기본 모듈로 쓸 수 있는 느린 해시 — 비밀번호마다 다른 salt 를 붙인다
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=8, p=1, maxmem=2 ** 26, dklen=32)
    return f"scrypt${SCRYPT_N}$8$1${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    _, n, r, p, salt, digest = stored.split("$")
    candidate = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                               maxmem=2 ** 26, dklen=len(digest) // 2)
    return hmac.compare_digest(candidate.hex(), digest)   # 비교 시간으로 정답을 추측하지 못하게


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(conn: psycopg.Connection, user_id: int, response: Response) -> None:
    now = utcnow()
    conn.execute("DELETE FROM sessions WHERE expires_at < %s", (now,))   # 만료된 세션 정리
    token = secrets.token_urlsafe(32)
    conn.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
                 (token_hash(token), user_id, now + timedelta(days=SESSION_DAYS)))
    response.set_cookie(
        SESSION_COOKIE, token, max_age=SESSION_DAYS * 86400, path="/",
        httponly=True,                           # 스크립트가 쿠키를 읽지 못한다 (XSS 로 세션을 훔치기 어렵게)
        samesite="strict",                       # 다른 사이트에서 보낸 요청에는 쿠키를 붙이지 않는다 (CSRF 방어)
        secure=COOKIE_SECURE,
    )


def claim_legacy(conn: psycopg.Connection, user: User) -> None:
    # 주인 없는 v5 데이터를 LEGACY_OWNER 로 지정한 계정에 넘긴다
    if LEGACY_OWNER and user.username.casefold() == LEGACY_OWNER.casefold():
        conn.execute("UPDATE todos SET user_id = %s WHERE user_id IS NULL", (user.id,))
        conn.execute("UPDATE completions SET user_id = %s WHERE user_id IS NULL", (user.id,))


def current_user(token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None) -> User:
    if not token:
        raise HTTPException(401, LOGIN_REQUIRED)
    with transaction() as conn:                  # 모든 요청마다 거치는 곳이라 잠그지 않는다
        row = conn.execute(
            """SELECT users.id, users.username FROM sessions JOIN users ON users.id = sessions.user_id
               WHERE sessions.token_hash = %s AND sessions.expires_at > %s""",
            (token_hash(token), utcnow())).fetchone()
    if row is None:
        raise HTTPException(401, LOGIN_REQUIRED)
    return User(id=row["id"], username=row["username"])


CurrentUser = Annotated[User, Depends(current_user)]


# ---------- 반복 할 일 ----------

def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())   # 월요일


def period_passed(todo: TodoItem, now: date) -> bool:
    if not (todo.completed and todo.completed_on):
        return False
    if todo.repeat == "daily":
        return todo.completed_on < now
    if todo.repeat == "weekly":
        return week_start(todo.completed_on) < week_start(now)
    return False


def next_due(due: date | None, repeat: Repeat, now: date) -> date | None:
    # 지난 마감일을 반복 주기만큼 밀어서 오늘 이후의 가장 가까운 날로 맞춘다
    if due is None or due >= now:
        return due
    step = 1 if repeat == "daily" else 7
    return due + timedelta(days=step * math.ceil((now - due).days / step))


def occurrences(todo: TodoItem, start: date, end: date, now: date) -> list[tuple[date, bool]]:
    """start~end 기간에 이 할 일이 달력에 나타날 날짜와 '미리 보기(projected)' 여부.

    - 마감일이 없는 할 일은 달력에 나타나지 않는다 (어느 날에 둘지 정할 기준이 없다).
    - 반복하지 않는 할 일은 마감일 하루에만 나타난다.
    - 반복 할 일은 마감일과, 그 뒤로 반복 주기마다 돌아올 날에 나타난다.
      다만 미리 보기는 오늘 이후만 — 지나간 날은 실제로 반복되지 않았으므로 그리지 않는다.
    """
    due = todo.due_date
    if due is None:
        return []
    if todo.repeat == "none":
        return [(due, False)] if start <= due <= end else []

    step = timedelta(days=1 if todo.repeat == "daily" else 7)
    found = [(due, False)] if start <= due <= end else []
    first = max(due + step, start, now)          # 미리 보기는 마감일 다음 주기부터, 오늘 이후만
    # first 를 반복 주기에 맞춘다 (매주 반복이면 마감일과 같은 요일)
    offset = (first - due).days % step.days
    day = first + timedelta(days=(step.days - offset) % step.days)
    while day <= end:
        found.append((day, True))
        day += step
    return found


def month_range(month: str) -> tuple[date, date]:
    year, mon = map(int, month.split("-"))
    start = date(year, mon, 1)
    following = date(year + mon // 12, mon % 12 + 1, 1)
    return start, following - timedelta(days=1)


def refresh_repeats(conn: psycopg.Connection, user_id: int) -> None:
    # 완료한 반복 할 일은 주기가 지나면 다시 미완료로 돌아온다 (완료 기록은 completions 에 남아 있다)
    now = today()
    rows = conn.execute("SELECT * FROM todos WHERE user_id = %s AND repeat <> 'none' AND completed", (user_id,))
    for todo in map(from_row, rows.fetchall()):
        if period_passed(todo, now):
            reset = todo.model_copy(update={
                "completed": False, "completed_on": None, "progress": 0,
                "subtasks": [s.model_copy(update={"done": False}) for s in todo.subtasks],
                "due_date": next_due(todo.due_date, todo.repeat, now),
            })
            write(conn, reset)


def write(conn: psycopg.Connection, todo: TodoItem) -> None:
    conn.execute(f"UPDATE todos SET {', '.join(c + ' = %s' for c in COLUMNS)} WHERE id = %s",
                 (*to_row(todo), todo.id))


def record_completion_change(conn: psycopg.Connection, user_id: int,
                             old: TodoItem | None, new: TodoItem) -> TodoItem:
    # 미완료 → 완료: 오늘 완료로 기록한다. 완료 → 미완료: 실수로 누른 것으로 보고 그 기록을 지운다.
    was_done = bool(old and old.completed)
    if new.completed and not was_done:
        conn.execute("INSERT INTO completions (user_id, todo_id, title, completed_on) VALUES (%s, %s, %s, %s)",
                     (user_id, new.id, new.title, today()))
        return new.model_copy(update={"completed_on": today()})
    if was_done and not new.completed:
        conn.execute("""DELETE FROM completions WHERE id = (
                            SELECT id FROM completions WHERE todo_id = %s AND completed_on = %s
                            ORDER BY id DESC LIMIT 1)""",
                     (new.id, old.completed_on))
        return new.model_copy(update={"completed_on": None})
    return new.model_copy(update={"completed_on": old.completed_on if old else None})


# ---------- 집중 타이머 ----------

RUNNING_LOG = "SELECT * FROM study_logs WHERE user_id = %s AND ended_at IS NULL"
USER_LOGS = "SELECT * FROM study_logs WHERE user_id = %s"


def log_end(row: Row, now: datetime) -> datetime:
    # 기록이 끝난 시각 — 실행 중이면 지금, 예정 시간(25분·4시간)을 넘겼으면 예정 시각까지만 센다
    started: datetime = row["started_at"]
    limit = started + timedelta(seconds=row["planned_seconds"])
    ended: datetime = row["ended_at"] or now
    return max(started, min(ended, limit))


def log_seconds(row: Row, now: datetime) -> int:
    return int((log_end(row, now) - row["started_at"]).total_seconds())


def close_finished_timer(conn: psycopg.Connection, user_id: int, now: datetime) -> None:
    # 예정 시간이 지난 타이머는 예정 시각에 끝난 것으로 기록한다 (포모도로 25분 자동 종료, 정지를 잊은 자유 모드)
    for row in conn.execute(RUNNING_LOG, (user_id,)).fetchall():
        limit = row["started_at"] + timedelta(seconds=row["planned_seconds"])
        if now >= limit:
            conn.execute("UPDATE study_logs SET ended_at = %s WHERE id = %s", (limit, row["id"]))


def running_timer(conn: psycopg.Connection, user_id: int, now: datetime) -> Timer:
    row = conn.execute(RUNNING_LOG, (user_id,)).fetchone()
    if row is None:
        return Timer(running=False)
    return Timer(running=True, todo_id=row["todo_id"], title=row["title"], mode=row["mode"],
                 started_at=row["started_at"], planned_seconds=row["planned_seconds"],
                 elapsed_seconds=log_seconds(row, now))


def stop_running(conn: psycopg.Connection, user_id: int, now: datetime) -> int:
    # 실행 중인 타이머를 지금 멈추고 기록된 시간(초)을 돌려준다 — 없으면 0
    row = conn.execute(RUNNING_LOG, (user_id,)).fetchone()
    if row is None:
        return 0
    conn.execute("UPDATE study_logs SET ended_at = %s WHERE id = %s", (log_end(row, now), row["id"]))
    return log_seconds(row, now)


def split_by_day(start: datetime, end: datetime) -> dict[date, int]:
    # 자정을 넘긴 기록은 날짜별로 나눠 센다 (날짜는 APP_TZ 기준 — 한국 시간 자정)
    result: dict[date, int] = {}
    current, end = start.astimezone(APP_TZ), end.astimezone(APP_TZ)
    while current < end:
        midnight = datetime.combine(current.date() + timedelta(days=1), time.min, tzinfo=APP_TZ)
        piece_end = min(end, midnight)
        result[current.date()] = result.get(current.date(), 0) + int((piece_end - current).total_seconds())
        current = piece_end
    return result


def study_by_day(conn: psycopg.Connection, user_id: int, now: datetime) -> dict[date, int]:
    total: dict[date, int] = {}
    for row in conn.execute(USER_LOGS, (user_id,)).fetchall():
        for day, seconds in split_by_day(row["started_at"], log_end(row, now)).items():
            total[day] = total.get(day, 0) + seconds
    return total


def study_by_todo(conn: psycopg.Connection, user_id: int, now: datetime) -> dict[int, int]:
    total: dict[int, int] = {}
    for row in conn.execute(USER_LOGS, (user_id,)).fetchall():
        total[row["todo_id"]] = total.get(row["todo_id"], 0) + log_seconds(row, now)
    return total


# ---------- 검색 ----------

def matches(todo: TodoItem, q: str, tag: str) -> bool:
    if tag and tag.casefold() not in (t.casefold() for t in todo.tags):
        return False
    if q:
        haystack = " ".join([todo.title, todo.description, *todo.tags, *(s.title for s in todo.subtasks)])
        return q.casefold() in haystack.casefold()
    return True


# ---------- API ----------

NOT_FOUND = {404: {"description": "To-Do item not found"}}   # API 문서(/docs)에 404 응답을 표시
UNAUTHORIZED = {401: {"description": LOGIN_REQUIRED}}
AUTH_REQUIRED = {**UNAUTHORIZED, **NOT_FOUND}

# 브라우저가 지키는 보안 헤더 — 클릭재킹(다른 사이트가 프레임으로 감싸기), MIME 추측, 외부 스크립트를 막는다
# 화면이 인라인 <script>·<style> 을 쓰므로 그 둘만 'unsafe-inline' 을 허용한다
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
}


@asynccontextmanager
async def lifespan(_: FastAPI):
    # 서버가 뜰 때 한 번 — 옮길 것이 없으면 아무 일도 안 한다 (SQLite 가 먼저, 그다음 아주 옛날 JSON)
    migrate_sqlite()
    migrate_legacy_json()
    try:
        yield
    finally:
        close_pool()                             # 서버가 꺼질 때(오류로 멈춰도) DB 연결을 정리한다


app = FastAPI(
    title="To-Do List API", version=APP_VERSION, lifespan=lifespan,
    docs_url="/docs" if ENABLE_DOCS else None,
    redoc_url="/redoc" if ENABLE_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_DOCS else None,
)


# Prometheus 메트릭(/metrics) — 경로별 요청 수·응답 시간을 자동으로 기록한다
# 로그인 없이 열려 있어야 Prometheus 가 가져갈 수 있다 (실습용. 운영에서는 프록시로 외부 접근을 막는다)
Instrumentator().instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)

# 액세스 로그 — 요청마다 한 줄을 표준 출력(stdout)에 쓴다
# Docker 가 stdout 을 컨테이너 로그로 저장하고, Alloy 가 그 로그를 읽어 Loki 로 보낸다 (앱은 Loki 를 모른다)
access_logger = logging.getLogger("todo.access")
access_logger.setLevel(logging.INFO)
if not access_logger.handlers:                   # 테스트에서 여러 번 import 돼도 핸들러가 겹치지 않게
    access_logger.addHandler(logging.StreamHandler(sys.stdout))
access_logger.propagate = False                  # 상위 로거로 넘겨 두 번 찍히는 것을 막는다
# uvicorn 기본 액세스 로그는 끈다 — 켜 두면 요청 하나에 두 줄이 남아 Loki 대시보드 카운트가 2배가 된다
logging.getLogger("uvicorn.access").disabled = True


@app.middleware("http")
async def log_requests(request: Request, call_next):
    started = perf_counter()
    response = await call_next(request)
    duration = perf_counter() - started
    # 경로는 라우트 모양으로 남긴다 (/todos/17 → /todos/{todo_id}) — 할 일 id 마다 그래프 선이 생기지 않게
    route = request.scope.get("route")
    path = getattr(route, "path", None) or request.url.path
    client = request.client.host if request.client else "-"
    # 형식: IP - "METHOD PATH HTTP/1.1" 상태코드 응답시간 — Grafana 의 LogQL pattern 이 이 형식으로 나눠 읽는다
    access_logger.info(f'{client} - "{request.method} {path} HTTP/1.1" {response.status_code} {duration:.3f}s')
    return response


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.update(SECURITY_HEADERS)
    return response


@app.post("/auth/signup", status_code=201, responses={409: {"description": "이미 있는 아이디"}})
def signup(payload: SignupIn, response: Response) -> User:
    password_hash = hash_password(payload.password)   # 오래 걸리는 계산은 트랜잭션을 열기 전에
    with transaction() as conn:
        # 같은 아이디(대소문자 무시)가 있으면 유니크 인덱스에 걸려 아무것도 넣지 않는다 — 동시에 가입해도 한 명만 성공
        row = conn.execute("""INSERT INTO users (username, password_hash, created_at) VALUES (%s, %s, %s)
                              ON CONFLICT DO NOTHING RETURNING id""",
                           (payload.username, password_hash, utcnow())).fetchone()
        if row is None:
            raise HTTPException(409, "이미 사용 중인 아이디입니다.")
        user = User(id=row["id"], username=payload.username)
        claim_legacy(conn, user)
        start_session(conn, user.id, response)
    return user


@app.post("/auth/login", responses={
    401: {"description": "아이디 또는 비밀번호가 올바르지 않음"},
    429: {"description": "로그인 시도 제한"},
})
def login(payload: LoginIn, response: Response) -> User:
    # 1) 읽기만 해서 계정을 찾고  2) 트랜잭션 밖에서 비밀번호를 검사한 뒤  3) 결과를 짧은 쓰기 트랜잭션으로 저장한다
    # 실패 횟수는 저장해야 하므로 트랜잭션을 끝낸(COMMIT) 뒤에 오류를 돌려준다
    now = utcnow()
    with transaction() as conn:
        row = conn.execute("SELECT * FROM users WHERE lower(username) = lower(%s)",
                           (payload.username.strip(),)).fetchone()
    if row is None:
        hash_password(payload.password)          # 없는 아이디도 같은 시간을 써서 아이디가 있는지 응답 시간으로 알 수 없게
        raise HTTPException(401, LOGIN_FAILED)
    if row["locked_until"] and row["locked_until"] > now:
        raise HTTPException(429, LOGIN_LOCKED)
    password_ok = verify_password(payload.password, row["password_hash"])

    with transaction() as conn:
        # 검사하는 사이 다른 요청이 실패 횟수를 바꿨을 수 있으니 최신 값을 다시 읽는다
        # FOR UPDATE: 이 계정 행을 잠가, 동시에 들어온 로그인 시도가 실패 횟수를 덮어쓰지 않게 한다
        current = conn.execute("SELECT failed_logins, locked_until FROM users WHERE id = %s FOR UPDATE",
                               (row["id"],)).fetchone()
        if current is None:                      # 그 사이 계정이 삭제됨
            outcome = "fail"
        elif current["locked_until"] and current["locked_until"] > now:
            outcome = "locked"
        elif not password_ok:
            failed = current["failed_logins"] + 1
            locked_until = now + timedelta(minutes=LOCK_MINUTES) if failed >= MAX_FAILED_LOGINS else None
            conn.execute("UPDATE users SET failed_logins = %s, locked_until = %s WHERE id = %s",
                         (0 if locked_until else failed, locked_until, row["id"]))
            outcome = "fail"
        else:
            conn.execute("UPDATE users SET failed_logins = 0, locked_until = NULL WHERE id = %s", (row["id"],))
            user = User(id=row["id"], username=row["username"])
            claim_legacy(conn, user)
            start_session(conn, user.id, response)
            outcome = "ok"
    if outcome == "locked":
        raise HTTPException(429, LOGIN_LOCKED)
    if outcome == "fail":
        raise HTTPException(401, LOGIN_FAILED)
    return user


@app.post("/auth/logout", status_code=204)
def logout(response: Response, token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None) -> None:
    if token:
        with transaction() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = %s", (token_hash(token),))
    response.delete_cookie(SESSION_COOKIE, path="/")


@app.get("/auth/me", responses=UNAUTHORIZED)
def me(user: CurrentUser) -> User:
    return user


@app.delete("/auth/me", status_code=204, responses=UNAUTHORIZED)  # 계정 삭제 — 내 할 일·기록·세션도 모두 지운다
def delete_account(user: CurrentUser, response: Response) -> None:
    with transaction(lock_user=user.id) as conn:
        conn.execute("DELETE FROM users WHERE id = %s", (user.id,))   # 나머지는 외래 키(ON DELETE CASCADE)가 지운다
    response.delete_cookie(SESSION_COOKIE, path="/")


@app.get("/todos", responses=UNAUTHORIZED)       # 목록 조회 — ?q=검색어 &tag=태그 로 거를 수 있다
def get_todos(user: CurrentUser, q: str = "", tag: str = "") -> list[TodoItem]:
    with transaction(lock_user=user.id) as conn:   # 반복 초기화로 쓸 수 있어서 잠근다
        refresh_repeats(conn, user.id)
        rows = conn.execute("SELECT * FROM todos WHERE user_id = %s ORDER BY id", (user.id,))
        todos = [from_row(r) for r in rows]
        studied = study_by_todo(conn, user.id, utcnow())
    return [t.model_copy(update={"study_seconds": studied.get(t.id, 0)})
            for t in todos if matches(t, q.strip(), tag.strip())]


@app.post("/todos", status_code=201, responses=UNAUTHORIZED)  # 추가 — id 는 서버가 매긴다
def create_todo(user: CurrentUser, payload: TodoIn) -> TodoItem:
    with transaction(lock_user=user.id) as conn:
        todo = TodoItem(id=0, **payload.model_dump())
        todo = todo.model_copy(update={"id": insert(conn, todo, user.id)})
        todo = record_completion_change(conn, user.id, None, todo)   # 처음부터 완료로 만들면 오늘 완료로 센다
        write(conn, todo)
    return todo


@app.put("/todos/{todo_id}", responses=AUTH_REQUIRED)  # 수정
def update_todo(user: CurrentUser, todo_id: int, payload: TodoIn) -> TodoItem:
    with transaction(lock_user=user.id) as conn:
        refresh_repeats(conn, user.id)
        old = fetch(conn, todo_id, user.id)      # 없거나 남의 id 면 여기서 404 (트랜잭션은 ROLLBACK)
        todo = record_completion_change(conn, user.id, old, TodoItem(id=todo_id, **payload.model_dump()))
        write(conn, todo)
        studied = study_by_todo(conn, user.id, utcnow()).get(todo_id, 0)
    return todo.model_copy(update={"study_seconds": studied})


@app.delete("/todos/{todo_id}", status_code=204, responses=AUTH_REQUIRED)  # 삭제 — 완료 기록(통계)은 남긴다
def delete_todo(user: CurrentUser, todo_id: int) -> None:
    now = utcnow()
    with transaction(lock_user=user.id) as conn:
        fetch(conn, todo_id, user.id)
        if running_timer(conn, user.id, now).todo_id == todo_id:   # 지우는 할 일의 타이머는 지금까지만 기록하고 멈춘다
            stop_running(conn, user.id, now)
        conn.execute("DELETE FROM todos WHERE id = %s AND user_id = %s", (todo_id, user.id))


@app.get("/stats", responses=UNAUTHORIZED)       # 학습 통계 — 연속 완료일과 최근 7일 완료 개수
def get_stats(user: CurrentUser) -> Stats:
    now = today()
    with transaction() as conn:                  # 읽기만 하므로 잠그지 않는다
        rows = conn.execute("""SELECT completed_on AS day, COUNT(*) AS n FROM completions
                               WHERE user_id = %s GROUP BY completed_on""", (user.id,)).fetchall()
        studied = study_by_day(conn, user.id, utcnow())   # 실행 중인 타이머도 지금까지의 시간을 포함
    per_day = {r["day"]: r["n"] for r in rows}

    # 오늘 아직 못 했어도 어제까지 이어졌으면 연속 기록은 살아 있다
    day = now if now in per_day else now - timedelta(days=1)
    streak = 0
    while day in per_day:
        streak += 1
        day -= timedelta(days=1)

    recent = [DayCount(date=now - timedelta(days=i), count=per_day.get(now - timedelta(days=i), 0),
                       study_seconds=studied.get(now - timedelta(days=i), 0))
              for i in reversed(range(STATS_DAYS))]
    return Stats(today=now, streak=streak, recent=recent,
                 recent_total=sum(d.count for d in recent), total=sum(per_day.values()),
                 study_today_seconds=studied.get(now, 0),
                 study_recent_seconds=sum(d.study_seconds for d in recent),
                 study_total_seconds=sum(studied.values()))


@app.get("/calendar", responses=UNAUTHORIZED)    # 달력 — 한 달 동안 날짜별 마감 할 일과 완료 횟수
def get_calendar(
    user: CurrentUser,
    month: Annotated[str | None, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
                                       description="YYYY-MM, 비우면 이번 달")] = None,
) -> Calendar:
    now = today()
    month = month or now.strftime("%Y-%m")
    start, end = month_range(month)
    with transaction(lock_user=user.id) as conn:
        refresh_repeats(conn, user.id)           # 목록과 같은 상태를 보이도록 반복 초기화를 먼저 한다
        todos = [from_row(r) for r in conn.execute(
            "SELECT * FROM todos WHERE user_id = %s AND due_date IS NOT NULL ORDER BY id", (user.id,))]
        done_rows = conn.execute(
            """SELECT completed_on AS day, COUNT(*) AS n FROM completions
               WHERE user_id = %s AND completed_on BETWEEN %s AND %s GROUP BY completed_on""",
            (user.id, start, end)).fetchall()
        studied = study_by_day(conn, user.id, utcnow())
    done_per_day = {r["day"]: r["n"] for r in done_rows}

    items: dict[date, list[CalendarItem]] = {}
    for todo in todos:
        for day, projected in occurrences(todo, start, end, now):
            items.setdefault(day, []).append(CalendarItem(
                id=todo.id, title=todo.title, repeat=todo.repeat, projected=projected,
                completed=todo.completed and not projected,   # 다음 주기는 아직 하지 않은 일
                overdue=not projected and not todo.completed and day < now,
            ))
    for day_items in items.values():                # 칸에 몇 개만 보이므로 실제 마감을 반복 예정보다 앞에
        day_items.sort(key=lambda item: (item.projected, item.id))
    days = [CalendarDay(date=start + timedelta(days=i), items=items.get(start + timedelta(days=i), []),
                        completed=done_per_day.get(start + timedelta(days=i), 0),
                        study_seconds=studied.get(start + timedelta(days=i), 0))
            for i in range((end - start).days + 1)]
    return Calendar(month=month, today=now, days=days)


@app.get("/timer", responses=UNAUTHORIZED)       # 지금 돌아가는 집중 타이머 (새로고침·다른 기기에서도 이어진다)
def get_timer(user: CurrentUser) -> Timer:
    now = utcnow()
    with transaction(lock_user=user.id) as conn:
        close_finished_timer(conn, user.id, now)
        return running_timer(conn, user.id, now)


@app.post("/todos/{todo_id}/timer", status_code=201, responses=AUTH_REQUIRED)  # 집중 시작
def start_timer(user: CurrentUser, todo_id: int, payload: TimerStart | None = None) -> Timer:
    # 타이머는 한 번에 하나 — 다른 할 일의 타이머가 돌고 있으면 지금까지 기록하고 바꾼다
    mode = payload.mode if payload else "pomodoro"
    now = utcnow()
    with transaction(lock_user=user.id) as conn:
        todo = fetch(conn, todo_id, user.id)     # 없거나 남의 할 일이면 404
        close_finished_timer(conn, user.id, now)
        stop_running(conn, user.id, now)
        conn.execute("""INSERT INTO study_logs (user_id, todo_id, title, mode, started_at, planned_seconds)
                        VALUES (%s, %s, %s, %s, %s, %s)""",
                     (user.id, todo_id, todo.title, mode, now,
                      POMODORO_SECONDS if mode == "pomodoro" else MAX_FOCUS_SECONDS))
        return running_timer(conn, user.id, now)


@app.post("/timer/stop", responses={**UNAUTHORIZED, 409: {"description": "실행 중인 타이머가 없음"}})  # 집중 정지
def stop_timer(user: CurrentUser) -> TimerStopped:
    now = utcnow()
    with transaction(lock_user=user.id) as conn:
        close_finished_timer(conn, user.id, now)
        if not running_timer(conn, user.id, now).running:
            raise HTTPException(409, "실행 중인 타이머가 없습니다.")
        return TimerStopped(recorded_seconds=stop_running(conn, user.id, now))


@app.get("/version")                             # 화면 배지가 읽어가는 앱 버전 (로그인 없이 볼 수 있다)
def get_version() -> dict[str, str]:
    return {"version": APP_VERSION}


@app.get("/", include_in_schema=False)           # 화면 서빙 — 로그인 화면도 같은 페이지가 보여 준다
def read_root() -> FileResponse:
    return FileResponse(INDEX_FILE, media_type="text/html")
