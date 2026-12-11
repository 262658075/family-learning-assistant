"""测试夹具。

说明：
- 没设 `TEST_DATABASE_URL` 时跑在 SQLite 内存库上（快，覆盖面 = 应用层逻辑）；
- 设了 `TEST_DATABASE_URL` 时跑在真 PostgreSQL 上：
  schema 由 alembic 迁移建（含触发器），每个测试只 TRUNCATE 数据，不重建表。
- 真 PG 模式覆盖：触发器、复合约束、部分唯一索引、并发/事务行为。
"""
import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "test-only-secret-" + "x" * 40)
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://test:test@127.0.0.1:5432/test")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import get_db
from app.main import app
from app.models import Base

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_pg_schema_ready = None        # 已初始化的测试库名（换库要重新确认）


def _safe_test_db_name(url: str) -> str:
    """只允许对名字以 `_test` 结尾的库做重建；其他一律拒绝。

    这是防「TEST_DATABASE_URL 配错指到开发库/生产库」的第一道闸：
    重建要 DROP SCHEMA public CASCADE，误操作会清空整个库。
    """
    from sqlalchemy.engine import make_url

    db = make_url(url).database or ""
    print(f"[tests] PG 测试库：{db}", file=sys.stderr)
    if not db.endswith("_test"):
        raise RuntimeError(
            f"拒绝连接 {db!r}：测试库名必须以 _test 结尾（防止误删开发/生产库）")
    return db


def _expected_identity(url: str) -> tuple:
    """从 URL 推出「预期身份」：主机、端口、库名、账号。"""
    from sqlalchemy.engine import make_url

    u = make_url(url)
    return (u.host, u.port, u.database, u.username)


def _assert_connected_test_db(eng, url: str) -> None:
    """核对连接的实际身份（服务器 / 库 / 账号）与 URL 一致。"""
    import socket

    host, port, db, user_ = _expected_identity(url)
    with eng.connect() as conn:
        actual_db = conn.execute(text("SELECT current_database()")).scalar()
        actual_user = conn.execute(text("SELECT current_user")).scalar()
        actual_host = conn.execute(text("SELECT inet_server_addr()")).scalar()
        actual_port = conn.execute(text("SELECT inet_server_port()")).scalar()
    print(f"[tests] 已连接 {actual_user}@{actual_host}:{actual_port}/{actual_db}", file=sys.stderr)

    if actual_db != db:
        raise RuntimeError(f"连接到的库是 {actual_db!r}，与 URL 里的 {db!r} 不一致，拒绝继续")
    if user_ and actual_user != user_:
        raise RuntimeError(f"连接账号是 {actual_user!r}，与 URL 里的 {user_!r} 不一致，拒绝继续")

    loopback = {"127.0.0.1", "::1", "localhost"}
    # 本地端口映射（Docker/WSL）：连的是 127.0.0.1，服务器看到的却是容器内网地址，
    # 端口也可能是宿主机端口 → 只记录，不硬比。
    mapped = host in loopback and str(actual_host) not in loopback
    if not mapped and host:
        host_ok = str(actual_host) == host
        if not host_ok and host not in loopback:
            try:                                  # 域名 vs IP：解析后比较
                host_ok = socket.gethostbyname(host) == str(actual_host)
            except OSError:
                host_ok = False
        if not host_ok:
            raise RuntimeError(
                f"连到的服务器是 {actual_host!r}，与 URL 里的 {host!r} 不一致，拒绝继续")
        if port and actual_port != port:
            raise RuntimeError(
                f"连到的端口是 {actual_port!r}，与 URL 里的 {port!r} 不一致，拒绝继续")


def _ensure_pg_schema(url: str) -> None:
    """PG 测试库用 alembic 建 schema（这样触发器/部分索引/约束才是真的）。"""
    global _pg_schema_ready
    db_name = _safe_test_db_name(url)
    key = _expected_identity(url)          # 服务器/端口/库/账号 一起当缓存键
    if _pg_schema_ready == key:
        return
    eng = create_engine(url)
    _assert_connected_test_db(eng, url)
    with eng.connect() as conn:
        has_version = inspect(conn).has_table("alembic_version")
        current = None
        if has_version:
            current = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    # 迁移链的 head 写死在这里会漂；用 alembic heads 拿
    head = subprocess.run(
        [sys.executable, "-m", "alembic", "heads"],
        cwd=str(_BACKEND_DIR), capture_output=True, text=True, check=True,
    ).stdout.strip().split()[0]
    if current != head:
        # 会删整个 public schema：必须显式确认
        if os.environ.get("ALLOW_TEST_DB_RESET") != "1":
            eng.dispose()
            raise RuntimeError(
                "测试库需要重建 schema（会 DROP SCHEMA public CASCADE）。"
                "确认是专用测试库后，设 ALLOW_TEST_DB_RESET=1 再跑。")
        with eng.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(_BACKEND_DIR), check=True,
            env={**os.environ, "DATABASE_URL": url},
        )
    eng.dispose()
    _pg_schema_ready = key


def _truncate_all(eng) -> None:
    names = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with eng.begin() as conn:
        conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))


@pytest.fixture(autouse=True, scope="session")
def _disable_auto_proposal():
    """测试里关掉「自动提炼记忆」。

    那个后台任务会另开 SessionLocal（连 settings.database_url，也就是真库），
    跑测试不该碰真库，也不该因为连不上而拖慢。
    """
    from app.core.config import settings
    settings.auto_memory_proposal = False
    yield


@pytest.fixture(autouse=True)
def _reset_login_backoff():
    """每个测试都清空登录失败退避计数。

    退避状态在进程内存里（按 IP 记），测试共用同一个 TestClient IP；
    不清的话，前一个测试攒的失败次数会让后一个测试莫名其妙拿到 429。
    """
    from app.core import login_backoff

    login_backoff.reset()
    yield
    login_backoff.reset()


@pytest.fixture()
def engine():
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        from sqlalchemy.engine import make_url

        _ensure_pg_schema(url)
        eng = create_engine(url)
        # TRUNCATE 之前也核对一次：不能只在建 schema 时校验
        _assert_connected_test_db(eng, url)
        _truncate_all(eng)
        yield eng
        eng.dispose()
    else:
        eng = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(eng)
        yield eng
        eng.dispose()


@pytest.fixture()
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


@pytest.fixture()
def client(session_factory):
    def override_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture()
def db(session_factory):
    session = session_factory()
    yield session
    session.close()


def register(client, email="parent@example.com", family_name="My Family", password="LocalOnly-ChangeThis123!"):
    resp = client.post("/api/v1/auth/register", json={
        "email": email,
        "password": password,
        "display_name": "Parent",
        "family_name": family_name,
    })
    assert resp.status_code == 201, resp.text
    return resp.json()["access_token"]


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def create_child(client, token, name="Student A", family_id=None):
    headers = auth(token)
    if family_id:
        headers["X-Family-Id"] = str(family_id)
    resp = client.post("/api/v1/children", headers=headers, json={
        "display_name": name,
        "grade": "小学四年级",
        "preferred_language": "zh-CN",
    })
    # v2.0 起建档人不再自动拿聊天/审核权（产品规则：建档 ≠ 能读全部私聊）。
    # 测试里把「建档人自己要用」的四项显式补上——这正是真实产品里授权页的动作。
    if resp.status_code == 201:
        child_id = resp.json()["id"]
        me = client.get("/api/v1/auth/me", headers=headers).json()
        for perm in ("create_chat", "send_message", "read_chat", "review_memory"):
            body = {"user_id": me["id"], "permission": perm, "granted": True}
            # 规则 C：给自己授敏感权限要显式确认 + 理由
            if perm in ("read_chat", "review_memory"):
                body["confirm_self_grant"] = True
                body["reason"] = "测试准备：建档人需要这项权限"
            grant = client.post(f"/api/v1/children/{child_id}/permissions", headers=headers,
                                json=body)
            assert grant.status_code == 200, grant.text
    return resp

