import json
import logging
import os
import re
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict

# 단위 테스트는 실제 PostgreSQL 에서 돈다 — 테스트마다 모든 테이블을 비우므로 반드시 테스트 전용 DB 를 준다
#   예) TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:5432/todo_test pytest fastapi-app/tests
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
if not TEST_DATABASE_URL:
    pytest.exit("TEST_DATABASE_URL 이 없습니다 — 테스트용 PostgreSQL 주소를 주세요 "
                "(예: postgresql://postgres:test@127.0.0.1:5432/todo_test)", returncode=4)
if "test" not in conninfo_to_dict(TEST_DATABASE_URL).get("dbname", ""):
    # 운영 DB 주소를 실수로 넣으면 실제 데이터가 지워진다 → DB 이름에 test 가 들어간 DB 에서만 돈다
    pytest.exit("TEST_DATABASE_URL 의 DB 이름에 'test' 가 들어가야 합니다 (테스트가 테이블을 비운다)", returncode=4)
try:                                             # 접속이 안 되면 테스트마다 기다리지 말고 바로 알려 준다
    psycopg.connect(TEST_DATABASE_URL, connect_timeout=5).close()
except psycopg.OperationalError as error:
    pytest.exit(f"테스트용 PostgreSQL 에 접속할 수 없습니다 (DB 가 떠 있는지, 주소·DB 이름 확인): {error}", returncode=4)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL  # main 을 import 하기 전에 — 앱이 이 DB 로 접속한다

# main.py 가 있는 fastapi-app 폴더를 import 경로에 추가 — 어느 폴더에서 pytest 를 실행해도 main 을 찾는다
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from main import app, save_todos, load_todos, TodoItem  # noqa: E402

client = TestClient(app)                         # 매 테스트 tester 로 로그인된 클라이언트

TODAY = date(2026, 10, 7)                        # 수요일 — 반복·통계 테스트가 날짜에 흔들리지 않게 고정
TESTER = {"username": "tester", "password": "password123"}
TESTER_ID = 1                                    # 매 테스트 새 DB 에서 처음 가입하므로 항상 1


class Clock:
    # main.today() 를 바꿔 끼워 "다음 날"을 흉내 낸다
    def __init__(self):
        self.now = TODAY

    def advance(self, days):
        self.now += timedelta(days=days)


def query(sql, params=()):
    # 앱을 거치지 않고 DB 에 저장된 값을 직접 확인한다
    with main.transaction() as conn:
        return conn.execute(sql, params).fetchall()


def empty_database():
    # 모든 테이블을 비우고 id 번호도 1부터 다시 시작한다
    with main.transaction() as conn:
        conn.execute(f"TRUNCATE {', '.join(main.TABLES)} RESTART IDENTITY CASCADE")


@pytest.fixture(scope="session", autouse=True)
def database_pool():
    yield
    main.close_pool()                            # 모든 테스트가 끝나면 DB 연결을 닫는다


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    # 테스트마다 빈 DB 에서 시작한다 (테스트 간 격리) — 예전 저장소(SQLite·JSON) 위치는 임시 폴더로
    # 테스트가 끝나면 tmp_path 와 monkeypatch 가 자동으로 원상 복구한다
    empty_database()
    monkeypatch.setattr(main, "SQLITE_FILE", tmp_path / "todos.db")
    monkeypatch.setattr(main, "LEGACY_FILES", [tmp_path / "todo.json"])
    monkeypatch.setattr(main, "SCRYPT_N", 2 ** 8)   # 비밀번호 해시를 가볍게 — 테스트 속도용 (운영은 2**15)
    monkeypatch.setattr(main, "LEGACY_OWNER", "")
    # v6 부터 모든 할 일 API 는 로그인이 필요하다 — tester 로 가입해 쿠키를 받아 둔다
    client.cookies.clear()
    response = client.post("/auth/signup", json=TESTER)
    assert response.status_code == 201
    assert response.json()["id"] == TESTER_ID


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(main, "today", lambda: c.now)
    return c


def create(**fields):
    response = client.post("/todos", json={"title": "코딩테스트 LV2", **fields})
    assert response.status_code == 201
    return response.json()


def update(todo, **fields):
    response = client.put(f"/todos/{todo['id']}", json={**todo, **fields})
    assert response.status_code == 200
    return response.json()


# ---------- 기본 CRUD (v1~) ----------

def test_get_todos_empty():
    response = client.get("/todos")
    assert response.status_code == 200
    assert response.json() == []


def test_get_todos_with_items():
    todo = TodoItem(id=1, title="Test", description="Test description", completed=False)
    save_todos([todo], user_id=TESTER_ID)  # save_todos 는 TodoItem 객체 리스트와 주인 id 를 받음
    response = client.get("/todos")
    assert response.status_code == 200
    assert len(response.json()) == 1
    assert response.json()[0]["title"] == "Test"


def test_create_todo():
    todo = {"title": "Test", "description": "Test description", "completed": False}  # id 는 보내지 않음
    response = client.post("/todos", json=todo)
    assert response.status_code == 201           # 생성 성공 = 201 Created
    assert response.json()["title"] == "Test"
    assert response.json()["id"] == 1            # id 는 서버가 부여
    assert len(load_todos()) == 1                # DB 에도 저장됐는지 확인


def test_ids_are_not_reused_after_delete():
    first = create()
    client.delete(f"/todos/{first['id']}")
    assert create()["id"] == first["id"] + 1     # 지운 id 를 다시 쓰면 옛 링크·기록이 엉뚱한 항목을 가리킨다


def test_create_todo_invalid():
    todo = {"description": "Test description"}   # 필수 필드 title 누락
    response = client.post("/todos", json=todo)
    assert response.status_code == 422


@pytest.mark.parametrize("title", ["", "   "])
def test_blank_title_rejected(title):
    # 공백만 있는 제목도 빈 제목으로 본다 (화면을 거치지 않고 API 로 보내도 막힌다)
    response = client.post("/todos", json={"title": title})
    assert response.status_code == 422


def test_title_is_trimmed():
    assert create(title="  코딩테스트 LV2  ")["title"] == "코딩테스트 LV2"


def test_update_todo():
    todo = TodoItem(id=1, title="Test", description="Test description", completed=False)
    save_todos([todo], user_id=TESTER_ID)
    updated_todo = {"title": "Updated", "description": "Updated description", "completed": True}
    response = client.put("/todos/1", json=updated_todo)
    assert response.status_code == 200
    assert response.json()["title"] == "Updated"
    assert load_todos()[0].completed is True


def test_update_todo_not_found():
    updated_todo = {"title": "Updated", "description": "Updated description", "completed": True}
    response = client.put("/todos/1", json=updated_todo)
    assert response.status_code == 404
    assert response.json()["detail"] == "To-Do item not found"   # 화면이 이 문구로 안내한다


def test_delete_todo():
    todo = TodoItem(id=1, title="Test", description="Test description", completed=False)
    save_todos([todo], user_id=TESTER_ID)
    response = client.delete("/todos/1")
    assert response.status_code == 204           # 삭제 성공 = 204 No Content (응답 본문 없음)
    assert load_todos() == []


def test_delete_todo_not_found():
    response = client.delete("/todos/1")
    assert response.status_code == 404


def test_version():
    assert client.get("/version").json() == {"version": "9.0.0"}


# ---------- 진행도 · 하위 작업 (v4~) ----------

def test_create_todo_progress_default():
    assert create()["progress"] == 0             # 진행도를 안 보내면 0%


@pytest.mark.parametrize("progress", [-1, 101])
def test_create_todo_progress_out_of_range(progress):
    response = client.post("/todos", json={"title": "코딩테스트 LV2", "progress": progress})
    assert response.status_code == 422          # 0~100 범위 밖은 거부


def test_update_todo_progress():
    save_todos([TodoItem(id=1, title="코딩테스트 LV2")], user_id=TESTER_ID)
    response = client.put("/todos/1", json={"title": "코딩테스트 LV2", "progress": 60})
    assert response.status_code == 200
    assert load_todos()[0].progress == 60        # DB 에도 반영됐는지 확인


def test_completed_without_subtasks_is_100_percent():
    assert create(completed=True, progress=30)["progress"] == 100   # 하위 작업이 없으면 완료 = 100%


def test_create_todo_subtasks_default_empty():
    assert create()["subtasks"] == []            # 하위 작업을 안 보내면 빈 목록


def test_subtasks_derive_progress():
    subtasks = [
        {"title": "문제 1 풀기", "done": True},
        {"title": "문제 2 풀기", "done": True},
        {"title": "문제 3 풀기", "done": False},
    ]
    # 클라이언트가 보낸 progress(10)는 무시되고 체크 비율(2/3 = 67%)로 정해진다
    assert create(progress=10, subtasks=subtasks)["progress"] == 67
    saved = load_todos()[0]
    assert [s.title for s in saved.subtasks] == ["문제 1 풀기", "문제 2 풀기", "문제 3 풀기"]
    assert saved.progress == 67


def test_update_subtask_recomputes_progress():
    todo = create(subtasks=[{"title": "문제 1"}, {"title": "문제 2"}])
    assert todo["progress"] == 0
    todo = update(todo, subtasks=[{"title": "문제 1", "done": True}, {"title": "문제 2", "done": True}])
    assert todo["progress"] == 100


@pytest.mark.parametrize("title", ["", "   "])
def test_subtask_blank_title_rejected(title):
    response = client.post("/todos", json={"title": "코딩테스트 LV2", "subtasks": [{"title": title}]})
    assert response.status_code == 422


def test_too_many_subtasks_rejected():
    subtasks = [{"title": f"문제 {i}"} for i in range(main.MAX_SUBTASKS + 1)]
    response = client.post("/todos", json={"title": "코딩테스트 LV2", "subtasks": subtasks})
    assert response.status_code == 422


# ---------- v4 데이터 옮겨 담기 (v5~) ----------

def write_legacy(rows):
    main.LEGACY_FILES[0].write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")


def claim_as_tester(monkeypatch):
    # tester 를 LEGACY_OWNER 로 지정하고 다시 로그인하면 주인 없는 할 일을 가져간다
    monkeypatch.setattr(main, "LEGACY_OWNER", "tester")   # 테스트가 끝나면 자동으로 되돌린다
    assert client.post("/auth/login", json=TESTER).status_code == 200


def test_migrate_legacy_json(monkeypatch):
    # v3 의 priority 가 남아 있어도 읽히고, 원래 id 가 그대로 유지된다
    write_legacy([
        {"id": 3, "title": "옛 할 일", "priority": "high"},
        {"id": 7, "title": "코딩테스트", "progress": 40, "subtasks": [{"title": "문제 1", "done": True}]},
    ])
    assert main.migrate_legacy_json() == 2
    claim_as_tester(monkeypatch)
    todos = client.get("/todos").json()
    assert [t["id"] for t in todos] == [3, 7]
    assert todos[0]["progress"] == 0
    assert todos[1]["progress"] == 100           # 하위 작업 기준으로 다시 계산
    assert create()["id"] == 8                   # 새 id 는 옮겨 온 id 다음부터
    # 다시 옮기지 않도록 이름을 바꿔 둔다
    assert not main.LEGACY_FILES[0].exists()
    assert main.LEGACY_FILES[0].with_name("todo.json.migrated").exists()


def test_migrate_skipped_when_db_has_data():
    create(title="이미 있는 할 일")
    write_legacy([{"id": 1, "title": "옛 할 일"}])
    assert main.migrate_legacy_json() == 0       # DB 에 데이터가 있으면 덮어쓰지 않는다
    assert [t["title"] for t in client.get("/todos").json()] == ["이미 있는 할 일"]


def test_migrate_empty_seed_file():
    # 레포에 들어 있는 fastapi-app/todo.json 은 빈 목록 — 서버가 처음 떠도 오류 없이 빈 상태로 시작한다
    write_legacy([])
    assert main.migrate_legacy_json() == 0
    assert client.get("/todos").json() == []
    assert main.LEGACY_FILES[0].exists()         # 빈 파일은 이름을 바꾸지 않는다 (git 에서 삭제로 보이지 않게)


def test_migrate_without_legacy_file():
    assert main.migrate_legacy_json() == 0


def test_startup_runs_migration(monkeypatch):
    write_legacy([{"id": 1, "title": "옛 할 일"}])
    monkeypatch.setattr(main, "LEGACY_OWNER", "tester")
    with TestClient(app) as started:             # with 로 열어야 서버 시작(lifespan)이 실행된다
        assert started.post("/auth/login", json=TESTER).status_code == 200
        assert [t["title"] for t in started.get("/todos").json()] == ["옛 할 일"]


# ---------- 태그 · 검색 (v5~) ----------

def test_tags_default_empty():
    assert create()["tags"] == []


def test_tags_trimmed_and_deduplicated():
    todo = create(tags=[" LV2 ", "프로그래머스", "lv2", "LV2"])
    assert todo["tags"] == ["LV2", "프로그래머스"]  # 대소문자만 다른 중복은 처음 것만 남긴다


@pytest.mark.parametrize("tags", [
    ["a", "b", "c", "d", "e", "f"],              # 6개 — 최대 5개
    ["   "],                                    # 공백 태그
    ["x" * 21],                                 # 21자 — 최대 20자
])
def test_invalid_tags_rejected(tags):
    response = client.post("/todos", json={"title": "코딩테스트 LV2", "tags": tags})
    assert response.status_code == 422


def test_filter_by_tag():
    create(title="A", tags=["LV1"])
    create(title="B", tags=["LV2", "프로그래머스"])
    create(title="C", tags=["lv2"])
    titles = [t["title"] for t in client.get("/todos", params={"tag": "LV2"}).json()]
    assert titles == ["B", "C"]                  # 태그는 대소문자를 구분하지 않는다


@pytest.mark.parametrize("q, expected", [
    ("코딩", ["코딩테스트 LV2"]),                 # 제목
    ("백준", ["알고리즘"]),                        # 설명
    ("dfs", ["알고리즘"]),                         # 하위 작업 (대소문자 무시)
    ("프로그래머스", ["코딩테스트 LV2"]),          # 태그
    ("", ["코딩테스트 LV2", "알고리즘"]),          # 빈 검색어 = 전체
    ("없는말", []),
])
def test_search(q, expected):
    create(title="코딩테스트 LV2", tags=["프로그래머스"])
    create(title="알고리즘", description="백준 골드", subtasks=[{"title": "DFS 복습"}])
    assert [t["title"] for t in client.get("/todos", params={"q": q}).json()] == expected


def test_search_and_tag_together():
    create(title="LV2 1번", tags=["LV2"])
    create(title="LV2 2번", tags=["LV2"])
    create(title="LV1 2번", tags=["LV1"])
    titles = [t["title"] for t in client.get("/todos", params={"q": "2번", "tag": "LV2"}).json()]
    assert titles == ["LV2 2번"]


# ---------- 반복 할 일 (v5~) ----------

def test_repeat_default_none():
    assert create()["repeat"] == "none"


def test_invalid_repeat_rejected():
    response = client.post("/todos", json={"title": "코딩테스트 LV2", "repeat": "monthly"})
    assert response.status_code == 422


def test_daily_repeat_resets_next_day(clock):
    todo = create(repeat="daily", subtasks=[{"title": "문제 1"}, {"title": "문제 2"}])
    todo = update(todo, completed=True, subtasks=[{"title": "문제 1", "done": True}, {"title": "문제 2", "done": True}])
    assert todo["completed_on"] == TODAY.isoformat()

    assert client.get("/todos").json()[0]["completed"] is True     # 같은 날에는 완료 상태 그대로

    clock.advance(1)
    again = client.get("/todos").json()[0]
    assert again["completed"] is False                              # 다음 날 다시 미완료로
    assert again["completed_on"] is None
    assert again["progress"] == 0
    assert [s["done"] for s in again["subtasks"]] == [False, False]


def test_weekly_repeat_resets_next_week(clock):
    todo = update(create(repeat="weekly"), completed=True)           # 수요일에 완료
    clock.advance(4)                                                # 같은 주 일요일
    assert client.get("/todos").json()[0]["completed"] is True
    clock.advance(1)                                                # 다음 주 월요일
    again = client.get("/todos").json()[0]
    assert again["completed"] is False
    assert again["progress"] == 0                                   # 하위 작업이 없어도 진행도 100% → 0%
    assert todo["repeat"] == "weekly"


def test_daily_repeat_moves_past_due_date(clock):
    # 4일 전 마감인 매일 반복을 완료하면, 다음 날에는 마감일이 그날(오늘)로 따라온다
    # (5일 차이 — 이틀 간격으로 밀면 하루 넘어가서 틀린 계산이 드러난다)
    update(create(repeat="daily", due_date=(TODAY - timedelta(days=4)).isoformat()), completed=True)
    clock.advance(1)
    assert client.get("/todos").json()[0]["due_date"] == clock.now.isoformat()


def test_repeat_moves_past_due_date(clock):
    todo = update(create(repeat="weekly", due_date=TODAY.isoformat()), completed=True)
    clock.advance(9)                                                # 다음 주 금요일
    again = client.get("/todos").json()[0]
    assert again["due_date"] == (TODAY + timedelta(days=14)).isoformat()   # 오늘 이후의 가장 가까운 수요일
    assert todo["due_date"] == TODAY.isoformat()


def test_non_repeating_todo_stays_completed(clock):
    update(create(), completed=True)
    clock.advance(3)
    assert client.get("/todos").json()[0]["completed"] is True


@pytest.mark.parametrize("completed, completed_on, repeat, expected", [
    # 뮤테이션 테스트에서 찾은 구멍: API 는 '완료 + 반복' 할 일만 이 함수에 넘겨서 아래 경우를 한 번도 검사하지 않았다
    (False, TODAY - timedelta(days=1), "daily", False),   # 완료하지 않은 일은 되돌릴 것이 없다
    (True, None, "daily", False),                         # 완료한 날을 모르면 되돌리지 않는다
    (True, TODAY - timedelta(days=30), "none", False),    # 반복하지 않는 일은 아무리 지나도 그대로
    (True, TODAY, "daily", False),                        # 오늘 완료한 매일 반복 → 아직
    (True, TODAY - timedelta(days=1), "daily", True),     # 어제 완료한 매일 반복 → 다시 미완료로
    (True, TODAY - timedelta(days=2), "weekly", False),   # 같은 주(월요일 시작)
    (True, TODAY - timedelta(days=3), "weekly", True),    # 지난주 일요일
])
def test_period_passed(completed, completed_on, repeat, expected):
    todo = TodoItem(id=1, title="반복", completed=completed, completed_on=completed_on, repeat=repeat)
    assert main.period_passed(todo, TODAY) is expected


def test_client_cannot_set_completed_on(clock):
    todo = create()
    response = client.put(f"/todos/{todo['id']}", json={**todo, "completed_on": "2000-01-01"})
    assert response.json()["completed_on"] is None                  # 서버가 정하는 값이라 무시


# ---------- 학습 통계 (v5~) ----------

def stats():
    response = client.get("/stats")
    assert response.status_code == 200
    return response.json()


def test_stats_empty(clock):
    s = stats()
    assert s["today"] == TODAY.isoformat()
    assert s["streak"] == 0
    assert s["total"] == 0
    assert len(s["recent"]) == main.STATS_DAYS
    assert s["recent"][-1] == {"date": TODAY.isoformat(), "count": 0, "study_seconds": 0}   # 마지막이 오늘
    assert s["recent"][0]["date"] == (TODAY - timedelta(days=6)).isoformat()


def test_completing_counts_in_stats(clock):
    update(create(), completed=True)
    create(completed=True)                       # 처음부터 완료로 만들어도 센다
    s = stats()
    assert s["recent"][-1]["count"] == 2
    assert s["recent_total"] == 2
    assert s["total"] == 2
    assert s["streak"] == 1


def test_uncheck_removes_completion(clock):
    todo = update(create(), completed=True)
    update(todo, completed=False)                # 실수로 누른 체크를 풀면 기록도 지운다
    assert stats()["total"] == 0


def test_editing_completed_todo_does_not_double_count(clock):
    todo = update(create(), completed=True)
    edited = update(todo, description="메모 추가")   # 완료 상태에서 내용만 고쳐도 다시 세지 않는다
    assert stats()["total"] == 1
    assert edited["completed_on"] == TODAY.isoformat()   # 완료한 날도 그대로 (지워지면 반복 초기화가 안 된다)


def test_delete_keeps_history(clock):
    todo = update(create(), completed=True)
    client.delete(f"/todos/{todo['id']}")
    assert stats()["total"] == 1                 # 할 일을 지워도 공부한 기록은 남는다


def test_streak_counts_consecutive_days(clock):
    todo = create(repeat="daily")
    for _ in range(3):                           # 3일 연속 완료
        todo = update(client.get("/todos").json()[0], completed=True)
        clock.advance(1)
    assert stats()["streak"] == 3                # 오늘은 아직 안 했지만 어제까지 이어졌다
    clock.advance(1)
    assert stats()["streak"] == 0                # 하루를 건너뛰면 끊긴다
    assert stats()["total"] == 3
    assert todo["repeat"] == "daily"


def test_recent_window_drops_old_days(clock):
    update(create(), completed=True)
    clock.advance(main.STATS_DAYS)               # 7일 뒤에는 최근 7일 막대에서 빠진다
    s = stats()
    assert s["recent_total"] == 0
    assert s["total"] == 1


# ---------- 계정 · 로그인 (v6~) ----------

class UtcClock:
    # main.utcnow() 를 바꿔 끼워 세션 만료·로그인 잠금 시간을 흉내 낸다
    def __init__(self):
        self.now = datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc)

    def advance(self, **delta):
        self.now += timedelta(**delta)


@pytest.fixture
def utc(monkeypatch):
    c = UtcClock()
    monkeypatch.setattr(main, "utcnow", lambda: c.now)
    return c


def new_user(username, password="password123"):
    # 쿠키를 따로 갖는 새 브라우저처럼 동작하는 클라이언트
    other = TestClient(app)
    assert other.post("/auth/signup", json={"username": username, "password": password}).status_code == 201
    return other


@pytest.mark.parametrize("method, url", [
    ("get", "/todos"), ("post", "/todos"), ("put", "/todos/1"), ("delete", "/todos/1"),
    ("get", "/stats"), ("get", "/calendar"), ("get", "/auth/me"), ("delete", "/auth/me"),
    ("get", "/timer"), ("post", "/todos/1/timer"), ("post", "/timer/stop"),
])
def test_requires_login(method, url):
    anonymous = TestClient(app)
    response = getattr(anonymous, method)(url, **({"json": {"title": "x"}} if method in ("post", "put") else {}))
    assert response.status_code == 401
    assert response.json()["detail"] == "로그인이 필요합니다."   # 화면이 이 응답을 보고 로그인 창을 띄운다


def test_public_pages_without_login():
    anonymous = TestClient(app)
    assert anonymous.get("/").status_code == 200                # 로그인 화면도 같은 페이지
    assert anonymous.get("/version").status_code == 200


def test_signup_sets_safe_session_cookie():
    response = TestClient(app).post("/auth/signup", json={"username": "alice", "password": "password123"})
    assert response.status_code == 201
    assert response.json() == {"id": 2, "username": "alice"}    # 비밀번호는 응답에 없다
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie                                 # 스크립트가 읽지 못한다
    assert "samesite=strict" in cookie                          # 다른 사이트 요청에 붙지 않는다
    assert "max-age=604800" in cookie                           # 7일 뒤 만료 (서버 세션과 같은 기간)
    assert "path=/" in cookie                                   # 모든 주소에서 로그인이 유지된다
    assert len(response.cookies.get(main.SESSION_COOKIE)) >= 43   # 추측할 수 없는 길이의 토큰 (32바이트)


def test_password_is_hashed():
    stored = query("SELECT password_hash FROM users WHERE username = 'tester'")[0]["password_hash"]
    assert stored.startswith("scrypt$")
    assert TESTER["password"] not in stored


def test_duplicate_username_is_case_insensitive():
    response = TestClient(app).post("/auth/signup", json={"username": "TESTER", "password": "password123"})
    assert response.status_code == 409


@pytest.mark.parametrize("username, password", [
    ("ab", "password123"),                       # 아이디 3자 미만
    ("bad name!", "password123"),                # 영문·숫자·_ 외의 문자
    ("alice", "short"),                          # 비밀번호 8자 미만
])
def test_signup_validation(username, password):
    response = TestClient(app).post("/auth/signup", json={"username": username, "password": password})
    assert response.status_code == 422


def test_login_and_me():
    other = TestClient(app)
    assert other.post("/auth/login", json=TESTER).json() == {"id": TESTER_ID, "username": "tester"}
    assert other.get("/auth/me").json()["username"] == "tester"


@pytest.mark.parametrize("credentials", [
    {"username": "tester", "password": "wrong-password"},
    {"username": "nobody", "password": "password123"},
])
def test_login_failure_gives_same_message(credentials):
    # 틀린 비밀번호와 없는 아이디를 같은 응답으로 — 어떤 아이디가 있는지 알려 주지 않는다
    response = TestClient(app).post("/auth/login", json=credentials)
    assert response.status_code == 401
    assert response.json()["detail"] == "아이디 또는 비밀번호가 올바르지 않습니다."


def test_login_lockout_after_failures(utc):
    other = TestClient(app)
    wrong = {"username": "tester", "password": "wrong-password"}
    for _ in range(main.MAX_FAILED_LOGINS):
        assert other.post("/auth/login", json=wrong).status_code == 401
    assert other.post("/auth/login", json=TESTER).status_code == 429     # 맞는 비밀번호도 잠시 막힌다
    utc.advance(minutes=main.LOCK_MINUTES, seconds=1)
    assert other.post("/auth/login", json=TESTER).status_code == 200     # 시간이 지나면 풀린다


def test_successful_login_resets_failures(utc):
    other = TestClient(app)
    wrong = {"username": "tester", "password": "wrong-password"}
    for _ in range(main.MAX_FAILED_LOGINS - 1):
        other.post("/auth/login", json=wrong)
    assert other.post("/auth/login", json=TESTER).status_code == 200
    assert other.post("/auth/login", json=wrong).status_code == 401       # 다시 1번째 실패 — 잠기지 않는다


def test_logout_invalidates_session():
    token = client.cookies.get(main.SESSION_COOKIE)
    assert client.post("/auth/logout").status_code == 204
    assert client.get("/todos").status_code == 401
    stolen = TestClient(app, cookies={main.SESSION_COOKIE: token})       # 로그아웃한 토큰은 다시 쓸 수 없다
    assert stolen.get("/todos").status_code == 401


def test_session_expires(utc):
    other = TestClient(app)
    other.post("/auth/login", json=TESTER)
    utc.advance(days=main.SESSION_DAYS, seconds=1)
    assert other.get("/todos").status_code == 401


def test_forged_cookie_rejected():
    forged = TestClient(app, cookies={main.SESSION_COOKIE: "made-up-token"})
    response = forged.get("/todos")
    assert response.status_code == 401
    assert response.json()["detail"] == "로그인이 필요합니다."


def test_users_cannot_touch_each_others_todos():
    mine = update(create(title="tester 의 할 일"), completed=True)
    bob = new_user("bob")
    assert bob.get("/todos").json() == []                               # 남의 할 일은 목록에 없다
    assert bob.get("/todos", params={"q": "tester"}).json() == []        # 검색으로도 안 보인다
    assert bob.put(f"/todos/{mine['id']}", json={"title": "가로채기"}).status_code == 404
    assert bob.delete(f"/todos/{mine['id']}").status_code == 404        # 있는지조차 알려 주지 않는다
    assert bob.get("/stats").json()["total"] == 0                       # 통계도 사람별
    assert client.get("/todos").json()[0]["title"] == "tester 의 할 일"  # 원래 주인 것은 그대로


def test_delete_account_removes_only_own_data():
    create(title="tester 의 할 일")
    bob = new_user("bob")
    bob.post("/todos", json={"title": "bob 의 할 일", "completed": True})
    assert bob.delete("/auth/me").status_code == 204
    assert bob.get("/todos").status_code == 401
    assert TestClient(app).post("/auth/login", json={"username": "bob", "password": "password123"}).status_code == 401
    for table in ("todos", "completions", "sessions"):   # 외래 키(ON DELETE CASCADE)가 함께 지운다
        assert query(f"SELECT COUNT(*) AS n FROM {table} WHERE user_id = 2")[0]["n"] == 0
    assert [t["title"] for t in client.get("/todos").json()] == ["tester 의 할 일"]


def test_legacy_data_not_claimed_without_owner():
    # LEGACY_OWNER 를 정하지 않으면 주인 없는 v5 데이터는 아무도 가져가지 않는다
    # (배포 직후 통합 테스트의 일회용 계정이 가져갔다가 계정과 함께 지우는 사고를 막는다)
    write_legacy([{"id": 5, "title": "옛 할 일"}])
    main.migrate_legacy_json()
    client.post("/auth/login", json=TESTER)
    new_user("first_after_upgrade")
    assert client.get("/todos").json() == []
    assert query("SELECT COUNT(*) AS n FROM todos WHERE user_id IS NULL")[0]["n"] == 1


def test_legacy_data_claimed_only_by_owner(monkeypatch):
    write_legacy([{"id": 5, "title": "옛 할 일"}])
    main.migrate_legacy_json()
    monkeypatch.setattr(main, "LEGACY_OWNER", "Owner")    # 대소문자는 구분하지 않는다
    client.post("/auth/login", json=TESTER)
    assert client.get("/todos").json() == []                            # tester 는 주인이 아니다
    owner = new_user("owner")
    assert [t["title"] for t in owner.get("/todos").json()] == ["옛 할 일"]


# ---------- v8 SQLite → PostgreSQL 옮겨 담기 (v9~) ----------

V5_SQLITE = """
    CREATE TABLE todos (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '', completed INTEGER NOT NULL DEFAULT 0, due_date TEXT,
        progress INTEGER NOT NULL DEFAULT 0, subtasks TEXT NOT NULL DEFAULT '[]',
        tags TEXT NOT NULL DEFAULT '[]', repeat TEXT NOT NULL DEFAULT 'none', completed_on TEXT);
    CREATE TABLE completions (id INTEGER PRIMARY KEY AUTOINCREMENT, todo_id INTEGER NOT NULL,
        title TEXT NOT NULL, completed_on TEXT NOT NULL);
"""
# v8 의 SQLite 스키마 (v6 에서 user_id 열과 users · sessions, v8 에서 study_logs 가 생겼다)
V8_SQLITE = V5_SQLITE + """
    ALTER TABLE todos ADD COLUMN user_id INTEGER;
    ALTER TABLE completions ADD COLUMN user_id INTEGER;
    CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
        password_hash TEXT NOT NULL, failed_logins INTEGER NOT NULL DEFAULT 0, locked_until TEXT,
        created_at TEXT NOT NULL);
    CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires_at TEXT NOT NULL);
    CREATE TABLE study_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
        todo_id INTEGER NOT NULL, title TEXT NOT NULL, mode TEXT NOT NULL, started_at TEXT NOT NULL,
        planned_seconds INTEGER NOT NULL, ended_at TEXT);
"""


def write_sqlite(script, *rows):
    # 테스트용 예전 SQLite 파일 — (SQL, 값) 묶음으로 행을 넣는다
    with closing(sqlite3.connect(main.SQLITE_FILE)) as db:
        db.executescript(script)
        for sql, params in rows:
            db.execute(sql, params)
        db.commit()


def write_v8_sqlite():
    # 서버에 남아 있는 v8 DB 와 같은 모양: kslee(id 3)의 할 일·완료 기록·집중 기록·로그인 세션 + 주인 없는 v5 할 일
    future = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    write_sqlite(
        V8_SQLITE,
        ("INSERT INTO users (id, username, password_hash, locked_until, created_at) VALUES (3, 'kslee', ?, ?, ?)",
         (main.hash_password("password123"), "2026-10-01T00:05:00+00:00", "2026-10-01T00:00:00+00:00")),
        ("INSERT INTO sessions VALUES (?, 3, ?)", (main.token_hash("old-browser-token"), future)),
        ("INSERT INTO sessions VALUES (?, 99, ?)", (main.token_hash("orphan"), future)),   # 지워진 계정의 찌꺼기
        ("""INSERT INTO todos (id, user_id, title, completed, due_date, progress, subtasks, tags, repeat, completed_on)
            VALUES (5, 3, '코딩테스트 LV2', 1, '2026-10-20', 100, ?, ?, 'weekly', '2026-10-07')""",
         (json.dumps([{"title": "문제 1", "done": True}], ensure_ascii=False), json.dumps(["프로그래머스"], ensure_ascii=False))),
        ("INSERT INTO todos (id, title) VALUES (9, 'v5 할 일')", ()),
        ("INSERT INTO completions (user_id, todo_id, title, completed_on) VALUES (3, 5, '코딩테스트 LV2', '2026-10-07')", ()),
        ("""INSERT INTO study_logs (user_id, todo_id, title, mode, started_at, planned_seconds, ended_at)
            VALUES (3, 5, '코딩테스트 LV2', 'free', '2026-10-07T12:00:00+00:00', 14400, '2026-10-07T12:40:00+00:00')""", ()),
        # 지워진 계정(99)의 찌꺼기 — 외래 키에 걸리므로 옮기지 않아야 한다
        ("INSERT INTO todos (id, user_id, title) VALUES (11, 99, '찌꺼기')", ()),
        ("INSERT INTO completions (user_id, todo_id, title, completed_on) VALUES (99, 11, '찌꺼기', '2026-10-07')", ()),
        ("""INSERT INTO study_logs (user_id, todo_id, title, mode, started_at, planned_seconds, ended_at)
            VALUES (99, 11, '찌꺼기', 'free', '2026-10-07T12:00:00+00:00', 60, '2026-10-07T12:01:00+00:00')""", ()),
    )


def test_migrate_sqlite_v8_database(clock, caplog):   # 오늘 = 10/7 (완료한 주간 반복이 아직 초기화되지 않는 날)
    write_v8_sqlite()
    empty_database()                             # 새로 만든 PostgreSQL (아직 아무도 가입하지 않음)
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    assert main.migrate_sqlite() == 2            # kslee 의 할 일 + 주인 없는 v5 할 일 (찌꺼기는 빼고)
    # 서버 로그에 실제로 옮긴 개수를 남긴다 (배포할 때 docker compose logs 로 확인)
    assert "사용자 1명, 할 일 2개, 완료 기록 1개, 집중 기록 1개를 옮겼습니다" in caplog.text
    assert query("SELECT locked_until FROM users")[0]["locked_until"] == \
        datetime(2026, 10, 1, 0, 5, tzinfo=timezone.utc)   # 로그인 잠금 시각도 시각 자료형으로
    for table in ("todos", "completions", "study_logs"):
        assert query(f"SELECT COUNT(*) AS n FROM {table} WHERE user_id = 99")[0]["n"] == 0

    kslee = TestClient(app)
    assert kslee.post("/auth/login", json={"username": "KSLEE", "password": "password123"}).json() == \
        {"id": 3, "username": "kslee"}           # 비밀번호 해시를 그대로 옮겨서 같은 비밀번호로 로그인된다
    todo, = kslee.get("/todos").json()
    assert (todo["id"], todo["title"], todo["completed"], todo["due_date"], todo["repeat"]) == \
        (5, "코딩테스트 LV2", True, "2026-10-20", "weekly")
    assert todo["subtasks"] == [{"title": "문제 1", "done": True}]
    assert todo["tags"] == ["프로그래머스"]
    assert todo["study_seconds"] == 40 * 60      # 집중 기록도 옮겨졌다
    assert kslee.get("/stats").json()["total"] == 1
    # 브라우저에 남아 있던 로그인도 그대로 — 업그레이드했다고 다시 로그인할 필요가 없다
    old_browser = TestClient(app, cookies={main.SESSION_COOKIE: "old-browser-token"})
    assert old_browser.get("/auth/me").json()["username"] == "kslee"
    # 새 번호는 옮겨 온 번호 다음부터 — 옛 id 와 겹치지 않는다
    assert kslee.post("/todos", json={"title": "새 할 일"}).json()["id"] == 10
    assert new_user("newbie").get("/auth/me").json()["id"] == 4
    assert query("SELECT COUNT(*) AS n FROM todos WHERE user_id IS NULL")[0]["n"] == 1   # 주인 없는 v5 할 일
    assert query("SELECT COUNT(*) AS n FROM sessions WHERE user_id = 99")[0]["n"] == 0   # 찌꺼기는 버린다
    # 다시 옮기지 않도록 이름을 바꿔 둔다
    assert not main.SQLITE_FILE.exists()
    assert main.SQLITE_FILE.with_name("todos.db.migrated").exists()


def test_migrate_sqlite_v5_database(monkeypatch, clock):
    # v5 DB(user_id 열·users 표 없음)도 옮겨지고, LEGACY_OWNER 가 데이터와 통계를 가져간다
    write_sqlite(
        V5_SQLITE,
        ("INSERT INTO todos (id, title, completed, completed_on) VALUES (9, 'v5 할 일', 1, '2026-10-07')", ()),
        ("INSERT INTO completions (todo_id, title, completed_on) VALUES (9, 'v5 할 일', '2026-10-07')", ()),
    )
    empty_database()
    assert main.migrate_sqlite() == 1
    monkeypatch.setattr(main, "LEGACY_OWNER", "owner")
    owner = new_user("owner")
    assert [(t["id"], t["title"]) for t in owner.get("/todos").json()] == [(9, "v5 할 일")]
    assert owner.get("/stats").json()["total"] == 1


def test_migrate_sqlite_skipped_when_postgres_has_data():
    write_v8_sqlite()                            # tester 가 이미 가입한 DB — 덮어쓰거나 섞지 않는다
    assert main.migrate_sqlite() == 0
    assert [r["username"] for r in query("SELECT username FROM users")] == ["tester"]
    assert main.SQLITE_FILE.exists()


def test_migrate_sqlite_without_file():
    assert main.migrate_sqlite() == 0


def test_migrate_sqlite_failure_copies_nothing():
    # 중간에 실패하면 한 트랜잭션이라 하나도 옮기지 않는다 — 파일도 그대로 두어 고친 뒤 다시 옮길 수 있다
    write_sqlite(V8_SQLITE, ("INSERT INTO todos (id, user_id, title, subtasks) VALUES (1, NULL, '깨진 행', 'not json')", ()))
    empty_database()
    with pytest.raises(json.JSONDecodeError):
        main.migrate_sqlite()
    assert query("SELECT COUNT(*) AS n FROM todos")[0]["n"] == 0
    assert main.SQLITE_FILE.exists()


def test_startup_migrates_sqlite():
    write_v8_sqlite()
    empty_database()
    with TestClient(app) as started:             # with 로 열어야 서버 시작(lifespan)이 실행된다
        assert started.post("/auth/login", json={"username": "kslee", "password": "password123"}).status_code == 200
        assert [t["id"] for t in started.get("/todos").json()] == [5]


def test_security_headers():
    headers = client.get("/").headers
    assert headers["x-frame-options"] == "DENY"                         # 클릭재킹 방지
    assert headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert client.get("/todos").headers["x-frame-options"] == "DENY"    # API 응답에도 붙는다


@pytest.mark.parametrize("url", ["/docs", "/redoc", "/openapi.json"])
def test_api_docs_disabled_by_default(url):
    assert client.get(url).status_code == 404


# ---------- 모니터링 (Prometheus) ----------

def test_metrics_endpoint_without_login():
    client.get("/todos")                         # 요청을 하나 보내 두면 메트릭에 기록된다
    response = TestClient(app).get("/metrics")   # Prometheus 는 로그인 없이 가져간다
    assert response.status_code == 200
    body = response.text
    assert "http_requests_total" in body
    assert 'handler="/todos"' in body
    assert 'status="2xx"' in body                # 과제 PromQL 의 status="2xx" 와 같은 형태로 묶여 있다
    assert "http_request_duration_seconds_bucket" in body


def test_metrics_hidden_from_api_docs():
    assert "/metrics" not in [route.path for route in app.routes if getattr(route, "include_in_schema", False)]


# ---------- 캘린더 (v7~) ----------

def calendar(month=None):
    response = client.get("/calendar", params={"month": month} if month else None)
    assert response.status_code == 200, response.text
    return response.json()


def day_items(cal, day):
    # 그 날짜 칸에 있는 할 일을 (제목, 미리 보기 여부) 로
    entry = next(d for d in cal["days"] if d["date"] == day)
    return [(i["title"], i["projected"]) for i in entry["items"]]


def dates_of(cal, title):
    return [d["date"] for d in cal["days"] if any(i["title"] == title for i in d["items"])]


def test_calendar_defaults_to_this_month(clock):
    cal = calendar()
    assert cal["month"] == "2026-10"
    assert cal["today"] == TODAY.isoformat()
    assert len(cal["days"]) == 31
    assert cal["days"][0]["date"] == "2026-10-01"
    assert cal["days"][-1]["date"] == "2026-10-31"


@pytest.mark.parametrize("month, last_day", [
    ("2026-02", "2026-02-28"),                   # 평년 2월
    ("2028-02", "2028-02-29"),                   # 윤년 2월
    ("2026-12", "2026-12-31"),                   # 12월 → 다음 해로 넘어가는 계산
])
def test_calendar_month_lengths(clock, month, last_day):
    assert calendar(month)["days"][-1]["date"] == last_day


@pytest.mark.parametrize("month", ["2026-13", "2026-00", "2026-1", "abc", "2026/10"])
def test_calendar_rejects_bad_month(month):
    assert client.get("/calendar", params={"month": month}).status_code == 422


def test_calendar_shows_todo_on_due_date_only(clock):
    create(title="마감 있음", due_date="2026-10-20")
    create(title="마감 없음")                    # 마감일이 없으면 달력에 나타나지 않는다
    cal = calendar()
    assert dates_of(cal, "마감 있음") == ["2026-10-20"]
    assert dates_of(cal, "마감 없음") == []
    assert dates_of(calendar("2026-11"), "마감 있음") == []


def test_calendar_marks_overdue_and_completed(clock):
    create(title="지난 마감", due_date="2026-10-05")
    update(create(title="끝낸 일", due_date="2026-10-03"), completed=True)
    cal = calendar()
    late = next(d for d in cal["days"] if d["date"] == "2026-10-05")["items"][0]
    done = next(d for d in cal["days"] if d["date"] == "2026-10-03")["items"][0]
    assert (late["overdue"], late["completed"]) == (True, False)
    assert (done["overdue"], done["completed"]) == (False, True)   # 끝낸 일은 마감이 지나도 overdue 아님


def test_calendar_weekly_repeat_projection(clock):
    create(title="주간 모의고사", repeat="weekly", due_date="2026-10-07")
    cal = calendar()
    assert dates_of(cal, "주간 모의고사") == ["2026-10-07", "2026-10-14", "2026-10-21", "2026-10-28"]
    assert day_items(cal, "2026-10-07") == [("주간 모의고사", False)]   # 실제 마감일
    assert day_items(cal, "2026-10-14") == [("주간 모의고사", True)]    # 다음 주기 미리 보기
    # 다음 달에도 같은 요일(수요일)로 이어진다
    assert dates_of(calendar("2026-11"), "주간 모의고사") == ["2026-11-04", "2026-11-11", "2026-11-18", "2026-11-25"]


def test_calendar_daily_repeat_skips_past_projection(clock):
    # 마감이 지난 매일 반복: 실제 마감일(10/5)은 overdue 로 남고, 미리 보기는 오늘(10/7)부터만
    create(title="매일 1문제", repeat="daily", due_date="2026-10-05")
    days = dates_of(calendar(), "매일 1문제")
    assert days[0] == "2026-10-05"
    assert "2026-10-06" not in days                    # 지나간 날은 반복되지 않았으므로 그리지 않는다
    assert days[1:] == [f"2026-10-{d:02d}" for d in range(7, 32)]


def test_calendar_projection_is_not_completed(clock):
    update(create(title="주간", repeat="weekly", due_date="2026-10-07"), completed=True)
    cal = calendar()
    today_item = next(d for d in cal["days"] if d["date"] == "2026-10-07")["items"][0]
    next_item = next(d for d in cal["days"] if d["date"] == "2026-10-14")["items"][0]
    assert today_item["completed"] is True
    assert next_item["completed"] is False             # 다음 주 것은 아직 하지 않은 일


def test_calendar_counts_completions(clock):
    update(create(title="A"), completed=True)
    update(create(title="B"), completed=True)
    clock.advance(1)
    update(create(title="C"), completed=True)
    cal = calendar()
    counts = {d["date"]: d["completed"] for d in cal["days"] if d["completed"]}
    assert counts == {"2026-10-07": 2, "2026-10-08": 1}


def test_calendar_is_per_user(clock):
    create(title="tester 의 할 일", due_date="2026-10-20")
    update(create(title="완료"), completed=True)
    bob = new_user("bob")
    cal = bob.get("/calendar").json()
    assert all(d["items"] == [] and d["completed"] == 0 for d in cal["days"])


def test_calendar_lists_real_due_before_projection(clock):
    # 칸에 몇 개만 보이므로, 같은 날이면 실제 마감이 반복 예정보다 앞에 온다
    create(title="매일 반복", repeat="daily", due_date="2026-10-07")
    create(title="20일 마감", due_date="2026-10-20")
    assert day_items(calendar(), "2026-10-20") == [("20일 마감", False), ("매일 반복", True)]


def shown(due, repeat, start="2026-10-01", end="2026-10-31"):
    # 달력 계산 함수만 직접 불러서 (날짜, 미리 보기) 목록을 본다 — 화면은 그 달 밖 날짜를 버리므로 API 로는 안 보이는 실수까지 잡는다
    todo = TodoItem(id=1, title="x", due_date=due, repeat=repeat)
    return [(d.isoformat(), p) for d, p in main.occurrences(todo, date.fromisoformat(start), date.fromisoformat(end), TODAY)]


@pytest.mark.parametrize("due, expected", [
    ("2026-10-01", [("2026-10-01", False)]),     # 달의 첫날 (경계)
    ("2026-10-31", [("2026-10-31", False)]),     # 달의 마지막 날 (경계)
    ("2026-09-30", []),                          # 하루 전 달
    ("2026-11-01", []),                          # 하루 뒤 달
])
def test_occurrences_month_edges(due, expected):
    assert shown(due, "none") == expected


def test_occurrences_weekly_due_on_first_day():
    assert shown("2026-10-01", "weekly") == [("2026-10-01", False), ("2026-10-08", True), ("2026-10-15", True),
                                             ("2026-10-22", True), ("2026-10-29", True)]


def test_occurrences_weekly_due_on_last_day():
    # 마지막 날 마감인 매주 반복: 실제 마감일은 보이고, 다음 주기(11/7)는 이 달 밖이라 없다
    assert shown("2026-10-31", "weekly") == [("2026-10-31", False)]


def test_occurrences_weekly_due_before_month():
    # 지난달 마감인 매주 반복: 실제 마감일은 이 달에 없고, 미리 보기만 오늘(10/7)부터 같은 요일로
    assert shown("2026-09-30", "weekly") == [("2026-10-07", True), ("2026-10-14", True), ("2026-10-21", True),
                                             ("2026-10-28", True)]


def test_occurrences_future_month_starts_inside_month():
    # 다음 달을 볼 때 미리 보기는 그 달 1일 이후부터 (달 밖의 날짜를 만들지 않는다)
    assert shown("2026-10-07", "weekly", "2026-11-01", "2026-11-30") == [
        ("2026-11-04", True), ("2026-11-11", True), ("2026-11-18", True), ("2026-11-25", True)]


# ---------- 동시 요청 · 잠금 (v7 부하 테스트에서 찾은 문제 → v9 PostgreSQL) ----------

def open_transactions():
    # 이 DB 에서 트랜잭션을 연 채로 있는 다른 연결 수 (풀에서 쉬고 있는 연결은 세지 않는다)
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as other:
        return other.execute("""SELECT COUNT(*) FROM pg_stat_activity
                                WHERE datname = current_database() AND pid <> pg_backend_pid()
                                  AND xact_start IS NOT NULL""").fetchone()[0]


@contextmanager
def lock_held_for_tester():
    # 다른 요청이 tester 의 쓰기 잠금을 쥔 채 아직 끝나지 않은 상태를 만든다
    with psycopg.connect(TEST_DATABASE_URL) as writer:
        writer.execute("SELECT pg_advisory_xact_lock(%s, %s)", (main.USER_LOCK, TESTER_ID))
        yield writer
        writer.rollback()


def test_signup_hashes_password_outside_transaction(monkeypatch):
    seen = []
    real = main.hash_password

    def spy(password):
        seen.append(open_transactions())
        return real(password)

    monkeypatch.setattr(main, "hash_password", spy)
    assert TestClient(app).post("/auth/signup", json={"username": "alice", "password": "password123"}).status_code == 201
    assert seen == [0]                           # 해시를 계산하는 동안 DB 연결·잠금을 쥐고 있지 않다


def test_login_verifies_password_outside_transaction(monkeypatch):
    seen = []
    real = main.verify_password

    def spy(password, stored):
        seen.append(open_transactions())
        return real(password, stored)

    monkeypatch.setattr(main, "verify_password", spy)
    assert TestClient(app).post("/auth/login", json=TESTER).status_code == 200
    assert seen == [0]


def test_reads_are_not_blocked_by_a_writer():
    # 다른 요청이 tester 의 쓰기 잠금을 쥐고 있어도, 로그인 확인·통계 조회는 기다리지 않고 바로 응답한다 (MVCC)
    with lock_held_for_tester() as writer:
        writer.execute("INSERT INTO completions (user_id, todo_id, title, completed_on) "
                       "VALUES (%s, 0, 'x', '2026-10-07')", (TESTER_ID,))
        started = perf_counter()
        assert client.get("/auth/me").status_code == 200
        assert client.get("/stats").json()["total"] == 0      # 아직 COMMIT 전이라 보이지 않는다
        assert perf_counter() - started < 2                  # 잠금을 기다렸다면 여기까지 오지 못한다


def test_other_users_do_not_wait_for_a_users_lock():
    # SQLite 는 DB 전체를 잠가 모든 사용자가 기다렸다 — 이제는 같은 사용자의 쓰기끼리만 기다린다
    bob = new_user("bob")
    with lock_held_for_tester():
        started = perf_counter()
        assert bob.post("/todos", json={"title": "bob 의 할 일"}).status_code == 201
        assert perf_counter() - started < 2


def test_same_user_writes_are_serialized(clock):
    # 같은 할 일을 여러 탭에서 동시에 완료해도 완료 기록은 하나 — 잠금이 없으면 모두 '미완료'를 읽고 각자 기록한다
    todo = create()
    token = client.cookies.get(main.SESSION_COOKIE)

    def complete(_):
        tab = TestClient(app, cookies={main.SESSION_COOKIE: token})
        return tab.put(f"/todos/{todo['id']}", json={**todo, "completed": True}).status_code

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(complete, range(8))) == [200] * 8
    assert stats()["total"] == 1


def test_concurrent_signup_with_same_username():
    # 같은 아이디(대소문자만 다름)로 동시에 가입하면 한 명만 성공하고 나머지는 409 — 500 이 나면 안 된다
    def signup(i):
        name = "racer" if i % 2 else "RACER"
        return TestClient(app).post("/auth/signup", json={"username": name, "password": "password123"}).status_code

    with ThreadPoolExecutor(6) as pool:
        assert sorted(pool.map(signup, range(6))) == [201] + [409] * 5


# ---------- PostgreSQL 스키마 (v9~) ----------

def test_schema_uses_real_column_types():
    # SQLite 처럼 글자로 저장하지 않고 DB 가 형식을 검사한다
    rows = query("""SELECT table_name, column_name, data_type FROM information_schema.columns
                    WHERE table_schema = current_schema()""")
    types = {(r["table_name"], r["column_name"]): r["data_type"] for r in rows}
    assert types[("todos", "completed")] == "boolean"
    assert types[("todos", "due_date")] == "date"
    assert types[("todos", "subtasks")] == "jsonb"
    assert types[("todos", "tags")] == "jsonb"
    assert types[("study_logs", "started_at")] == "timestamp with time zone"
    assert types[("users", "locked_until")] == "timestamp with time zone"


@pytest.mark.parametrize("sql", [
    "UPDATE todos SET progress = 101",           # 진행도는 0~100
    "UPDATE todos SET repeat = 'monthly'",       # 반복은 none · daily · weekly
    "UPDATE todos SET user_id = 999",            # 없는 사용자의 할 일
])
def test_database_rejects_invalid_rows(sql):
    # API 를 거치지 않고 DB 에 직접 써도 잘못된 값은 DB 가 막는다 (CHECK · 외래 키)
    create()
    with pytest.raises(psycopg.IntegrityError):
        query(sql + " RETURNING id")


def test_forked_process_opens_its_own_pool():
    # fork 된 프로세스(뮤테이션 테스트의 뮤턴트 실행 등)는 부모의 DB 연결을 같이 쓰지 않고 새로 연다
    parent = main.get_pool()
    main.forget_pool_after_fork()                # fork 직후 복제된 프로세스에서 불리는 함수
    try:
        assert main.get_pool() is not parent
        assert not parent.closed                 # 부모의 연결은 닫지 않는다 (닫으면 부모 쪽도 끊긴다)
        assert [t.title for t in load_todos()] == []
    finally:
        main._forked_pools.remove(parent)
        parent.close()


def test_schema_setup_is_idempotent():
    # 앱이 여러 번(여러 개) 떠도 테이블을 다시 만들거나 데이터를 지우지 않는다
    create(title="남아 있어야 하는 할 일")
    main.close_pool()
    assert [t.title for t in load_todos()] == ["남아 있어야 하는 할 일"]


# ---------- 집중 타이머 (v8~) ----------

@pytest.fixture
def focus(monkeypatch):
    # 날짜(today)와 시각(utcnow)을 함께 움직이는 시계 — 2026-10-07 12:00 UTC = 21:00 한국 시간
    class Clock:
        now = datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc)

        def advance(self, **delta):
            self.now += timedelta(**delta)

    c = Clock()
    monkeypatch.setattr(main, "utcnow", lambda: c.now)
    monkeypatch.setattr(main, "today", lambda: c.now.astimezone(main.APP_TZ).date())
    return c


def start(todo, mode=None):
    response = client.post(f"/todos/{todo['id']}/timer", json={"mode": mode} if mode else None)
    assert response.status_code == 201, response.text
    return response.json()


def stop():
    response = client.post("/timer/stop")
    assert response.status_code == 200, response.text
    return response.json()["recorded_seconds"]


def test_timer_idle_by_default(focus):
    assert client.get("/timer").json()["running"] is False


def test_timer_start_defaults_to_pomodoro(focus):
    todo = create(title="코딩테스트 LV2")
    timer = start(todo)
    assert timer["running"] is True
    assert (timer["todo_id"], timer["title"], timer["mode"]) == (todo["id"], "코딩테스트 LV2", "pomodoro")
    assert timer["planned_seconds"] == 25 * 60
    assert datetime.fromisoformat(timer["started_at"]) == focus.now   # 화면이 이 시각으로 남은 시간을 그린다
    focus.advance(minutes=10)
    assert client.get("/timer").json()["elapsed_seconds"] == 600   # 새로고침해도 서버가 이어서 센다
    assert client.get("/todos").json()[0]["study_seconds"] == 600  # 멈추기 전에도 할 일에 지금까지 시간이 보인다


def test_pomodoro_ends_exactly_at_25_minutes(focus):
    start(create(), "pomodoro")
    focus.advance(minutes=25)                    # 딱 25분이 되는 순간 끝난다 (경계)
    assert client.get("/timer").json()["running"] is False
    assert client.get("/stats").json()["study_today_seconds"] == 25 * 60


def test_stop_records_time(focus):
    todo = create()
    start(todo, "free")
    focus.advance(minutes=40)
    assert stop() == 40 * 60
    assert client.get("/timer").json()["running"] is False
    assert client.get("/todos").json()[0]["study_seconds"] == 40 * 60
    stats = client.get("/stats").json()
    assert stats["study_today_seconds"] == 40 * 60
    assert stats["recent"][-1]["study_seconds"] == 40 * 60


def test_stop_without_timer_is_conflict(focus):
    assert client.post("/timer/stop").status_code == 409


def test_pomodoro_finishes_by_itself_at_25_minutes(focus):
    start(create(), "pomodoro")
    focus.advance(minutes=30)                    # 25분이 지나 자동 종료 — 넘긴 5분은 세지 않는다
    assert client.get("/timer").json()["running"] is False
    assert client.get("/stats").json()["study_today_seconds"] == 25 * 60
    assert client.post("/timer/stop").status_code == 409


def test_free_mode_caps_forgotten_timer(focus):
    start(create(), "free")
    focus.advance(hours=10)                      # 정지를 잊어도 4시간까지만 센다
    assert client.get("/timer").json()["running"] is False
    assert client.get("/stats").json()["study_total_seconds"] == main.MAX_FOCUS_SECONDS


def test_running_timer_counts_in_stats(focus):
    start(create(), "free")
    focus.advance(minutes=15)
    assert client.get("/stats").json()["study_today_seconds"] == 15 * 60   # 멈추기 전에도 지금까지 시간이 보인다


def test_starting_another_todo_switches_timer(focus):
    first, second = create(title="A"), create(title="B")
    start(first, "free")
    focus.advance(minutes=10)
    timer = start(second, "free")                # 타이머는 하나 — A 는 10분으로 기록하고 B 로 바꾼다
    assert timer["todo_id"] == second["id"]
    focus.advance(minutes=5)
    stop()
    seconds = {t["title"]: t["study_seconds"] for t in client.get("/todos").json()}
    assert seconds == {"A": 600, "B": 300}


def test_timer_splits_across_midnight(focus):
    focus.now = datetime(2026, 10, 7, 14, 30, tzinfo=timezone.utc)   # 한국 시간 23:30
    start(create(), "free")
    focus.advance(hours=1)                                           # 다음 날 00:30
    stop()
    days = {d["date"]: d["study_seconds"] for d in client.get("/stats").json()["recent"]}
    assert days["2026-10-07"] == 30 * 60
    assert days["2026-10-08"] == 30 * 60
    calendar_days = {d["date"]: d["study_seconds"] for d in client.get("/calendar").json()["days"]}
    assert calendar_days["2026-10-07"] == 30 * 60
    assert calendar_days["2026-10-08"] == 30 * 60


@pytest.mark.parametrize("mode", ["", "sprint"])
def test_timer_rejects_bad_mode(focus, mode):
    todo = create()
    assert client.post(f"/todos/{todo['id']}/timer", json={"mode": mode}).status_code == 422


def test_timer_on_missing_or_others_todo(focus):
    assert client.post("/todos/999/timer").status_code == 404
    mine = create()
    bob = new_user("bob")
    assert bob.post(f"/todos/{mine['id']}/timer").status_code == 404   # 남의 할 일로는 시작할 수 없다
    assert bob.get("/timer").json()["running"] is False


def test_timers_are_per_user(focus):
    start(create(), "free")
    bob = new_user("bob")
    assert bob.get("/timer").json()["running"] is False
    focus.advance(minutes=20)
    stop()
    assert bob.get("/stats").json()["study_total_seconds"] == 0


def test_deleting_todo_stops_its_timer_but_keeps_time(focus):
    todo = create()
    start(todo, "free")
    focus.advance(minutes=12)
    assert client.delete(f"/todos/{todo['id']}").status_code == 204
    assert client.get("/timer").json()["running"] is False
    assert client.get("/stats").json()["study_total_seconds"] == 12 * 60   # 공부한 시간은 통계에 남는다


def test_client_cannot_set_study_seconds(focus):
    todo = create()
    updated = update(todo, study_seconds=99999)
    assert updated["study_seconds"] == 0


def test_delete_account_removes_study_logs(focus):
    bob = new_user("bob")
    todo = bob.post("/todos", json={"title": "bob"}).json()
    bob.post(f"/todos/{todo['id']}/timer", json={"mode": "free"})
    focus.advance(minutes=5)
    assert bob.delete("/auth/me").status_code == 204
    assert query("SELECT COUNT(*) AS n FROM study_logs WHERE user_id = 2")[0]["n"] == 0


def test_database_allows_one_running_timer_per_user(focus):
    # 실행 중인 타이머는 사용자마다 하나 — 코드를 거치지 않고 직접 넣어도 DB(부분 유니크 인덱스)가 거부한다
    start(create(), "free")
    with pytest.raises(psycopg.errors.UniqueViolation):
        query("""INSERT INTO study_logs (user_id, todo_id, title, mode, started_at, planned_seconds)
                 VALUES (%s, 1, 'x', 'free', now(), 60) RETURNING id""", (TESTER_ID,))


# ---------- 액세스 로그 (Loki · #9) ----------

@pytest.fixture
def access_log():
    # 액세스 로그를 메모리에 받아 본다 (실제로는 stdout → Docker → Alloy → Loki)
    import io
    import logging
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    main.access_logger.addHandler(handler)
    yield stream
    main.access_logger.removeHandler(handler)


ACCESS_LINE = re.compile(r'^\S+ - "(?P<method>[A-Z]+) (?P<path>\S+) HTTP/1\.1" (?P<status>\d{3}) (?P<duration>\d+\.\d{3})s$')


def test_access_log_one_line_per_request_in_loki_format(access_log):
    client.get("/version")
    todo = create()
    client.get(f"/todos/{todo['id']}/missing")
    lines = access_log.getvalue().splitlines()
    parsed = [ACCESS_LINE.match(line) for line in lines]
    assert all(parsed), lines                    # LogQL pattern `<ip> - "<method> <path> <_>" <status> <duration>` 과 같은 모양
    assert [(m["method"], m["path"], m["status"]) for m in parsed] == [
        ("GET", "/version", "200"),
        ("POST", "/todos", "201"),
        ("GET", f"/todos/{todo['id']}/missing", "404"),   # 없는 경로는 실제 주소 그대로
    ]


def test_access_log_groups_paths_by_route(access_log):
    todo = create()
    update(todo, title="바꾼 제목")
    client.delete(f"/todos/{todo['id']}")
    paths = [ACCESS_LINE.match(line)["path"] for line in access_log.getvalue().splitlines()]
    assert paths == ["/todos", "/todos/{todo_id}", "/todos/{todo_id}"]   # id 마다 다른 경로가 생기지 않는다


def test_uvicorn_access_log_disabled():
    import logging
    assert logging.getLogger("uvicorn.access").disabled is True   # 켜져 있으면 요청마다 두 줄 → 카운트 2배
