"""消息顺序必须稳定：先问后答。

2026-12-05 回归：SQLite 的 CURRENT_TIMESTAMP 只到秒，两条消息同一秒写入时
created_at 并列，排序退回随机 id，历史就变成「回答在问题前面」。
现在两条消息都用 Python 的微秒时间戳，顺序稳定。
"""
from tests.conftest import auth, create_child, register


def test_question_always_before_answer(client, monkeypatch):
    import app.api.v1.chat as chat_mod
    from app.ai.base import ChatResult

    class P:
        name = "fake"

        async def chat(self, messages, *, temperature=0.6, max_tokens=800):
            return ChatResult(content="答案在这里", model="fake-model")

    monkeypatch.setattr(chat_mod, "get_provider", lambda: P())

    token = register(client, email="order@example.com")
    child_id = create_child(client, token, "排序").json()["id"]
    conv_id = client.post(f"/api/v1/children/{child_id}/conversations",
                          headers=auth(token), json={}).json()["id"]

    for i in range(3):
        client.post(f"/api/v1/conversations/{conv_id}/messages",
                    headers=auth(token), json={"content": f"问题{i}"})

    history = client.get(f"/api/v1/conversations/{conv_id}/messages", headers=auth(token)).json()
    roles = [m["role"] for m in history]
    assert roles == ["user", "assistant", "user", "assistant", "user", "assistant"]
    assert [m["content"] for m in history if m["role"] == "user"] == ["问题0", "问题1", "问题2"]
