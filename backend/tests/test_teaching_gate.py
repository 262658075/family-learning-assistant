"""教学门 W1–W3 的接口级验收：路由真的按 resolver 的 mode 走。"""
import json
import uuid

from sqlalchemy import select

from app.ai.base import ChatResult
from app.models.teaching import ConversationTeachingState
from tests.conftest import auth, create_child, register


class ScriptedProvider:
    def __init__(self, contents):
        self.contents = list(contents)
        self.calls = []

    async def chat(self, messages, **kwargs):
        self.calls.append(messages)
        content = self.contents.pop(0) if len(self.contents) > 1 else self.contents[0]
        return ChatResult(content=content, model="fake-model")


def _setup(client, monkeypatch):
    token = register(client, email="teach@example.com", family_name="Teach Family")
    child = create_child(client, token, name="小鲸鱼")
    assert child.status_code == 201, child.text
    child_id = child.json()["id"]
    headers = auth(token)
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=headers, json={})
    assert conv.status_code == 201, conv.text
    return child_id, headers, conv.json()["id"]


def _say(client, headers, conv_id, text, provider, monkeypatch):
    import app.api.v1.chat as chat
    monkeypatch.setattr(chat, "get_provider", lambda: provider)
    return client.post(f"/api/v1/conversations/{conv_id}/messages",
                       headers=headers, json={"content": text})


def _json_payload(**overrides):
    body = {
        "say": "先算20×8，得到160。",
        "ask": "再算6×8是多少？",
        "step_kind": "hint",
        "values_used": [160],
        "final_answer_included": False,
        "done": False,
    }
    body.update(overrides)
    return json.dumps(body, ensure_ascii=False)


def _state(db, conv_id):
    db.expire_all()
    return db.execute(select(ConversationTeachingState).where(
        ConversationTeachingState.conversation_id == uuid.UUID(conv_id))).scalars().first()


def test_direct_mode_skips_guided_json_and_skill(client, db, monkeypatch):
    child_id, headers, conv_id = _setup(client, monkeypatch)
    provider = ScriptedProvider(["3+4=7"])
    resp = _say(client, headers, conv_id, "3+4等于多少", provider, monkeypatch)
    assert resp.status_code == 200, resp.text
    assert resp.json()["assistant_message"]["content"] == "3+4=7"
    system = provider.calls[0][0].content
    assert "这一轮按孩子要求直答" in system
    assert "只输出一个 JSON 对象" not in system
    assert "一条纪律" not in system
    assert _state(db, conv_id).state == "none"


def test_guided_mode_uses_json_and_waits_for_answer(client, db, monkeypatch):
    child_id, headers, conv_id = _setup(client, monkeypatch)
    provider = ScriptedProvider([_json_payload()])
    resp = _say(client, headers, conv_id, "26×8得多少？", provider, monkeypatch)
    assert resp.status_code == 200, resp.text
    body = resp.json()["assistant_message"]["content"]
    assert "先算20×8" in body
    assert "再算6×8" in body
    assert "208" not in body
    system = provider.calls[0][0].content
    assert "只输出一个 JSON 对象" in system
    assert "一条纪律" in system
    st = _state(db, conv_id)
    assert st.state == "awaiting_answer"
    assert st.last_question and "6×8" in st.last_question
    assert st.problem_id == "expr:26*8"


def test_invalid_guided_output_regenerates_once_then_safe_fallback(client, db, monkeypatch):
    child_id, headers, conv_id = _setup(client, monkeypatch)
    provider = ScriptedProvider(["答案是208。", "答案是208。"])
    resp = _say(client, headers, conv_id, "26×8得多少？", provider, monkeypatch)
    assert resp.status_code == 200, resp.text
    assert resp.json()["assistant_message"]["content"] == "先说说你想到哪一步啦？"
    assert len(provider.calls) == 2
    repair_system = provider.calls[1][0].content
    assert "没有按规定的 JSON 格式" in repair_system
    assert _state(db, conv_id).state == "retryable"


def test_answer_after_awaiting_can_confirm_and_close(client, db, monkeypatch):
    child_id, headers, conv_id = _setup(client, monkeypatch)
    first = ScriptedProvider([_json_payload()])
    resp = _say(client, headers, conv_id, "26×8得多少？", first, monkeypatch)
    assert resp.status_code == 200, resp.text
    assert _state(db, conv_id).state == "awaiting_answer"

    provider = ScriptedProvider([json.dumps({
        "say": "对，就是208。", "ask": "", "step_kind": "check",
        "values_used": [], "final_answer_included": False, "done": True,
    }, ensure_ascii=False)])
    resp = _say(client, headers, conv_id, "208", provider, monkeypatch)
    assert resp.status_code == 200, resp.text
    assert resp.json()["assistant_message"]["content"] == "对，就是208。"
    assert _state(db, conv_id).state == "none"


def test_explicit_direct_while_awaiting_overrides_guidance(client, db, monkeypatch):
    child_id, headers, conv_id = _setup(client, monkeypatch)
    first = ScriptedProvider([_json_payload()])
    resp = _say(client, headers, conv_id, "26×8得多少？", first, monkeypatch)
    assert resp.status_code == 200, resp.text
    assert _state(db, conv_id).state == "awaiting_answer"

    provider = ScriptedProvider(["208。可以用 20×8 加 6×8 算出来。"])
    resp = _say(client, headers, conv_id, "别问了，直接告诉我答案", provider, monkeypatch)
    assert resp.status_code == 200, resp.text
    assert "208" in resp.json()["assistant_message"]["content"]
    system = provider.calls[0][0].content
    assert "这一轮按孩子要求直答" in system
    assert "只输出一个 JSON 对象" not in system
    assert _state(db, conv_id).state == "none"


def test_non_math_does_not_load_teaching_skill(client, db, monkeypatch):
    child_id, headers, conv_id = _setup(client, monkeypatch)
    provider = ScriptedProvider(["今天辛苦啦，先歇一会儿。"])
    resp = _say(client, headers, conv_id, "今天作业好多", provider, monkeypatch)
    assert resp.status_code == 200, resp.text
    system = provider.calls[0][0].content
    assert "怎么带他做题" not in system
    assert "一条纪律" not in system
    assert _state(db, conv_id).state == "none"


def test_intermediate_equation_with_question_is_allowed(client, db, monkeypatch):
    child_id, headers, conv_id = _setup(client, monkeypatch)
    payload = _json_payload(
        say="50+5=？", ask="先算 50 加 5 等于多少？", step_kind="question",
        values_used=[50])
    provider = ScriptedProvider([payload])
    resp = _say(client, headers, conv_id, "100-45得多少？", provider, monkeypatch)
    assert resp.status_code == 200, resp.text
    body = resp.json()["assistant_message"]["content"]
    assert "50+5" in body and "等于多少" in body
    assert _state(db, conv_id).state == "awaiting_answer"


def test_two_questions_invalid_even_after_repair(client, db, monkeypatch):
    child_id, headers, conv_id = _setup(client, monkeypatch)
    bad = _json_payload(say="先算20×8。", ask="再算6×8？那 20×8 呢？")
    provider = ScriptedProvider([bad, bad])
    resp = _say(client, headers, conv_id, "26×8得多少？", provider, monkeypatch)
    assert resp.status_code == 200, resp.text
    assert resp.json()["assistant_message"]["content"] == "先说说你想到哪一步啦？"
    assert len(provider.calls) == 2
    assert _state(db, conv_id).state == "retryable"


def test_fullwidth_child_answer_confirms(client, db, monkeypatch):
    child_id, headers, conv_id = _setup(client, monkeypatch)
    first = ScriptedProvider([_json_payload()])
    assert _say(client, headers, conv_id, "26×8得多少？", first, monkeypatch).status_code == 200
    provider = ScriptedProvider([json.dumps({
        "say": "对，就是208。", "ask": "", "step_kind": "check",
        "values_used": [], "final_answer_included": False, "done": True,
    }, ensure_ascii=False)])
    resp = _say(client, headers, conv_id, "２０８", provider, monkeypatch)
    assert resp.status_code == 200, resp.text
    assert resp.json()["assistant_message"]["content"] == "对，就是208。"
    assert _state(db, conv_id).state == "none"
