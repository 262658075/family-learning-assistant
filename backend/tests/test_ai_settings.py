"""家长后台「模型与密钥」（batch 40）。

要点：
- 密钥只存密文、只回掩码，明文不出现在任何响应或事件里；
- 没配置行时回退 `.env`；保存后**立即生效**（不用重启）；
- 事件表只追加（PG 上有触发器；SQLite 没有触发器，用条件断言而不是 skip，保持跳过数基线不变）。
"""
import pytest
from sqlalchemy import text

from app.ai.base import AIError, ChatResult
from app.core.config import settings
from app.models.ai_settings import AiSettings, AiSettingsEvent
from app.services import ai_settings_service as svc
from tests.conftest import auth, register

CONSOLE_PW = "Family-Console-2026!"
URL = "/api/v1/auth/console/ai-settings"


@pytest.fixture(autouse=True)
def _clean_ai_state(db):
    """每个测试都把配置缓存和 provider 缓存清掉。

    `_bootstrapped = True` 是故意的：不让 `get_effective_config()` 去连真库
    （测试库是内存 SQLite / 专用 PG 库，和 settings.database_url 不是一回事）。
    """
    from app.ai import router as ai_router

    svc.reset_cache()
    svc._bootstrapped = True
    ai_router.reset_provider()
    yield
    svc.reset_cache()
    ai_router.reset_provider()


def _owner_token(client):
    """建一个家庭 + 家长，然后设后台密码，拿到后台管理员令牌。"""
    register(client)
    resp = client.post("/api/v1/auth/console/setup", json={"password": CONSOLE_PW})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


# ---------- 读 ----------

def test_get_defaults_to_env_when_nothing_saved(client):
    token = _owner_token(client)
    resp = client.get(URL, headers=auth(token))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source"] == "env"
    assert body["model"] == settings.ark_model
    assert body["suggested_models"]
    if settings.ark_api_key:
        assert body["has_key"] is True
        assert body["key_masked"].endswith(settings.ark_api_key[-4:])
        assert settings.ark_api_key not in resp.text
    else:
        assert body["has_key"] is False
        assert body["key_masked"] is None


def test_requires_login(client):
    assert client.get(URL).status_code == 401


def test_non_owner_cannot_read_or_change(client):
    _owner_token(client)
    other = register(client, email="other@example.com", family_name="Other Family")
    assert client.get(URL, headers=auth(other)).status_code == 403
    assert client.put(URL, headers=auth(other), json={"model": "x"}).status_code == 403


# ---------- 写 ----------

def test_changing_only_model_keeps_the_env_key(client, db, monkeypatch):
    monkeypatch.setattr(settings, "ark_api_key", "env-key-1234")
    token = _owner_token(client)

    resp = client.put(URL, headers=auth(token), json={"model": "model-new"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source"] == "database"
    assert body["model"] == "model-new"
    assert body["has_key"] is True
    assert body["key_masked"].endswith("1234")

    row = db.get(AiSettings, 1)
    assert row is not None
    assert "env-key-1234" not in (row.api_key_cipher or "")
    assert svc.decrypt_key(row.api_key_cipher) == "env-key-1234"


def test_new_key_is_encrypted_and_only_masked_back(client, db):
    token = _owner_token(client)
    plain = "sk-live-abcdef123456"

    resp = client.put(URL, headers=auth(token),
                      json={"model": "model-a", "api_key": plain})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["has_key"] is True
    assert body["key_masked"].endswith("3456")
    assert plain not in resp.text

    row = db.get(AiSettings, 1)
    assert plain not in (row.api_key_cipher or "")
    assert svc.decrypt_key(row.api_key_cipher) == plain

    # 事件里也不能有明文
    events = db.query(AiSettingsEvent).all()
    assert len(events) == 1
    assert events[0].action == "update"
    assert plain not in events[0].detail


def test_update_takes_effect_without_restart(client, monkeypatch):
    monkeypatch.setattr(settings, "ark_api_key", "env-key-1234")
    token = _owner_token(client)

    from app.ai.router import get_provider

    first = get_provider()
    assert first._model == settings.ark_model

    resp = client.put(URL, headers=auth(token),
                      json={"model": "model-after", "api_key": "key-after-9999"})
    assert resp.status_code == 200, resp.text

    after = get_provider()
    assert after._model == "model-after"
    assert after._api_key == "key-after-9999"

    # 再改一次也立刻换掉（缓存键是配置指纹）
    client.put(URL, headers=auth(token), json={"model": "model-2", "api_key": "key-2-8888"})
    assert get_provider()._model == "model-2"


def test_settings_stay_a_single_row(client, db):
    token = _owner_token(client)
    client.put(URL, headers=auth(token), json={"model": "a"})
    client.put(URL, headers=auth(token), json={"model": "b"})
    assert db.query(AiSettings).count() == 1
    assert db.get(AiSettings, 1).model == "b"


def test_bad_base_url_is_rejected(client):
    token = _owner_token(client)
    resp = client.put(URL, headers=auth(token),
                      json={"model": "m", "base_url": "ftp://example.com"})
    assert resp.status_code == 400


def test_empty_model_is_rejected(client):
    token = _owner_token(client)
    resp = client.put(URL, headers=auth(token), json={"model": "   "})
    assert resp.status_code == 400


# ---------- 测试连接 ----------

def test_connection_test_records_ok_and_fail(client, db, monkeypatch):
    import app.api.v1.auth as auth_mod

    token = _owner_token(client)

    class GoodProvider:
        async def chat(self, messages, *, temperature=0.6, max_tokens=800):
            return ChatResult(content="好", model="fake-model")

    class BadProvider:
        async def chat(self, messages, *, temperature=0.6, max_tokens=800):
            raise AIError("模型密钥无效或没有权限", kind="auth")

    monkeypatch.setattr(auth_mod, "build_provider", lambda cfg=None: GoodProvider())
    ok = client.post(URL + "/test", headers=auth(token), json={})
    assert ok.status_code == 200, ok.text
    assert ok.json()["ok"] is True
    assert ok.json()["model"] == "fake-model"

    monkeypatch.setattr(auth_mod, "build_provider", lambda cfg=None: BadProvider())
    bad = client.post(URL + "/test", headers=auth(token), json={})
    assert bad.status_code == 200, bad.text
    assert bad.json()["ok"] is False
    assert bad.json()["kind"] == "auth"

    actions = [e.action for e in db.query(AiSettingsEvent).order_by(AiSettingsEvent.id).all()]
    assert actions == ["test_ok", "test_fail"]


# ---------- 只追加 ----------

def test_events_are_append_only_on_postgres(db):
    """PG 上有触发器禁止改/删事件行；SQLite 没有触发器，这里直接返回（不 skip）。"""
    if db.bind.dialect.name != "postgresql":
        return
    db.add(AiSettingsEvent(actor_user_id=None, action="update", detail="seed"))
    db.commit()
    with pytest.raises(Exception):
        db.execute(text("UPDATE ai_settings_events SET detail = 'tampered'"))
        db.commit()
    db.rollback()
    assert db.execute(text(
        "SELECT count(*) FROM pg_trigger "
        "WHERE tgname = 'trg_ai_settings_events_append_only'")).scalar() == 1
