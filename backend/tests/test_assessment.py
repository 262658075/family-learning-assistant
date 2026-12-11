"""摸底试卷（batch 49）：出卷、权限、文件、以及孩子提示词的注入边界。

三条要守住的东西：
1. **家长能出、能下载**；孩子和协作者**没有这个出口**（"孩子那边不吐文件"）；
2. 模型不按格式吐 → 502 且**库里一行都不留**（不许半份残卷）；
3. 孩子的提示词只认 `active` 那一份，`draft` 一个字都不进；题目进、答案进数据块。
"""
import json
import uuid

import pytest
from sqlalchemy import select

from app.ai.base import AIError, ChatResult
from app.api.v1 import assessments as asm_mod
from app.models.assessment import Assessment
from tests.conftest import auth, create_child, register

LEVELS = ("基础", "中档", "提高", "基础", "中档", "提高", "基础", "中档")

PAPER = {
    "title": "小学四年级数学摸底卷",
    "items": [
        {"no": i + 1, "level": LEVELS[i], "type": "计算", "point": f"加法{i}",
         "stem": f"{i + 1} + {i + 1} = ____", "options": [],
         "answer": f"{2 * (i + 1)}。两个 {i + 1} 相加。", "hint": "先数个位"}
        for i in range(8)
    ],
}


class FakeProvider:
    name = "fake"

    def __init__(self, content: str | None = None, error: Exception | None = None):
        self.content = content if content is not None else json.dumps(PAPER)
        self.error = error
        self.calls = []

    async def chat(self, messages, *, temperature=0.6, max_tokens=800):
        self.calls.append(messages)
        if self.error:
            raise self.error
        return ChatResult(content=self.content, model="fake-model")


@pytest.fixture()
def fake_paper(monkeypatch):
    provider = FakeProvider()
    monkeypatch.setattr(asm_mod, "get_provider", lambda: provider)
    return provider


class EmptyThenPaper:
    """第一次把 max_tokens 全花在 reasoning 上，content 为空；第二次才吐卷。"""

    name = "empty-then-paper"

    def __init__(self):
        self.max_tokens = []

    async def chat(self, messages, *, temperature=0.6, max_tokens=800):
        self.max_tokens.append(max_tokens)
        if len(self.max_tokens) == 1:
            return ChatResult(content="", model="empty-then-paper")
        return ChatResult(content=json.dumps(PAPER), model="empty-then-paper")


def test_generation_retries_once_when_model_content_is_empty(client, monkeypatch):
    provider = EmptyThenPaper()
    monkeypatch.setattr(asm_mod, "get_provider", lambda: provider)
    token, child_id = _setup(client, email="empty-retry@example.com")
    resp = _generate(client, token, child_id)
    assert resp.status_code == 201, resp.text
    assert resp.json()["item_count"] == 6
    assert provider.max_tokens[:2] == [10000, 16000]


@pytest.fixture()
def fake_chat(monkeypatch):
    provider = FakeProvider(content="好呀，我们一题一题来。")
    monkeypatch.setattr("app.api.v1.chat.get_provider", lambda: provider)
    return provider


def _setup(client, email="paper@example.com", name="小明"):
    token = register(client, email=email)
    resp = create_child(client, token, name)
    assert resp.status_code == 201, resp.text
    return token, resp.json()["id"]


def _generate(client, token, child_id, **body):
    payload = {"subject": "数学", "item_count": 6}
    payload.update(body)
    return client.post(f"/api/v1/children/{child_id}/assessments",
                       headers=auth(token), json=payload)


def test_generate_then_download(client, fake_paper):
    token, child_id = _setup(client)
    resp = _generate(client, token, child_id)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "draft"
    assert body["item_count"] == 6                    # 8 道题里按请求截到 6 道
    assert "答案与思路" in body["content_md"]
    assert "小明" in body["content_md"]
    assert body["download_url"].endswith("/download")
    assert body["download_md_url"].endswith("/download?format=md")

    # 默认给打印版：双击在浏览器里打开就能按 Ctrl+P
    dl = client.get(f"/api/v1/assessments/{body['id']}/download", headers=auth(token))
    assert dl.status_code == 200, dl.text
    assert dl.headers["content-type"].startswith("text/html")
    html = dl.text
    assert html.lstrip().startswith("<!doctype html>")
    assert "姓名：" in html and "作答写在这里" in html
    assert "答案与思路" in html and "先别让孩子看" in html
    assert "小明" in html                              # 孩子名字进标题区
    disposition = dl.headers["content-disposition"]
    assert "attachment" in disposition and "filename*=UTF-8''" in disposition
    assert ".html" in disposition

    # 想再编辑就要 .md
    md = client.get(f"/api/v1/assessments/{body['id']}/download?format=md",
                    headers=auth(token))
    assert md.status_code == 200
    assert md.headers["content-type"].startswith("text/markdown")
    assert md.text.startswith("# ")
    assert ".md" in md.headers["content-disposition"]

    bad = client.get(f"/api/v1/assessments/{body['id']}/download?format=pdf",
                     headers=auth(token))
    assert bad.status_code == 422                      # 只认 html / md


def test_generate_keeps_stage_snapshot(client, fake_paper):
    token, child_id = _setup(client)
    body = _generate(client, token, child_id).json()
    assert body["stage"] == "primary_high"            # 小学四年级
    assert "启发型" in body["stage_label"]


def test_generated_items_keep_answers_for_parent_only(client, fake_paper):
    token, child_id = _setup(client)
    body = _generate(client, token, child_id).json()
    first = body["items"][0]
    assert first["answer"]                            # 家长能看到答案
    assert first["hint"]


def test_bad_model_output_leaves_no_row(client, monkeypatch, db):
    token, child_id = _setup(client)
    bad = FakeProvider(content="我觉得可以出这几道题，你看着办。")
    monkeypatch.setattr(asm_mod, "get_provider", lambda: bad)

    resp = _generate(client, token, child_id)
    assert resp.status_code == 502, resp.text
    assert "出卷失败" in resp.json()["detail"]

    db.rollback()                                     # 看真实落库情况
    rows = db.execute(select(Assessment)).scalars().all()
    assert rows == []


def test_model_error_is_reported_not_stored(client, monkeypatch, db):
    token, child_id = _setup(client)
    monkeypatch.setattr(asm_mod, "get_provider",
                        lambda: FakeProvider(error=AIError("额度用完了", kind="rate_limit")))
    resp = _generate(client, token, child_id)
    assert resp.status_code == 502
    assert "额度用完了" in resp.json()["detail"]
    db.rollback()
    assert db.execute(select(Assessment)).scalars().all() == []


def test_child_account_cannot_generate_or_download(client, fake_paper):
    """孩子那边不吐文件：连接口都不给。"""
    token, child_id = _setup(client, name="小明")
    paper = _generate(client, token, child_id).json()

    kid = client.post("/api/v1/auth/login",
                      json={"email": "小明@kid.local", "password": "123456"})
    assert kid.status_code == 200, kid.text
    kid_token = kid.json()["access_token"]

    assert _generate(client, kid_token, child_id).status_code == 403
    assert client.get(f"/api/v1/assessments/{paper['id']}/download",
                      headers=auth(kid_token)).status_code == 403
    assert client.get(f"/api/v1/assessments/{paper['id']}",
                      headers=auth(kid_token)).status_code == 403


def test_other_family_cannot_read(client, fake_paper):
    token, child_id = _setup(client, email="a@example.com")
    paper = _generate(client, token, child_id).json()

    other = register(client, email="b@example.com", family_name="Other Family")
    assert client.get(f"/api/v1/assessments/{paper['id']}/download",
                      headers=auth(other)).status_code == 404


def test_only_one_active_per_child(client, fake_paper):
    token, child_id = _setup(client)
    first = _generate(client, token, child_id).json()
    second = _generate(client, token, child_id).json()

    ok = client.post(f"/api/v1/assessments/{first['id']}/activate",
                     headers=auth(token), json={"active": True})
    assert ok.status_code == 200 and ok.json()["status"] == "active"

    ok = client.post(f"/api/v1/assessments/{second['id']}/activate",
                     headers=auth(token), json={"active": True})
    assert ok.status_code == 200 and ok.json()["status"] == "active"

    # 前一份必须退成 draft，不然孩子那边不知道该跟哪份
    detail = client.get(f"/api/v1/assessments/{first['id']}", headers=auth(token)).json()
    assert detail["status"] == "draft"

    listing = client.get(f"/api/v1/children/{child_id}/assessments", headers=auth(token)).json()
    assert sorted(r["status"] for r in listing) == ["active", "draft"]


def test_archive_hides_paper(client, fake_paper):
    token, child_id = _setup(client)
    paper = _generate(client, token, child_id).json()
    assert client.delete(f"/api/v1/assessments/{paper['id']}",
                         headers=auth(token)).status_code == 204
    listing = client.get(f"/api/v1/children/{child_id}/assessments", headers=auth(token)).json()
    assert listing == []
    assert client.get(f"/api/v1/assessments/{paper['id']}/download",
                      headers=auth(token)).status_code == 404


# ------------------------------------------------------------ 出题解析（真模型吐出来的东西千奇百怪）
def test_level_split_adds_up():
    from app.ai.assessment import level_split

    for total in (3, 6, 8, 12, 20):
        split = level_split(total)
        assert sum(split.values()) == total, (total, split)
        assert all(v >= 1 for v in split.values()), (total, split)


def test_parse_accepts_newlines_inside_stems():
    """模型写多行题干时字符串里会带真换行——strict JSON 解析不了，但我们得收。"""
    from app.ai.assessment import parse_result

    raw = ('{"title": "卷子", "items": [\n'
           '{"no": 1, "level": "基础", "stem": "第一行\n第二行", "answer": "1", "hint": "想一想"},\n'
           '{"no": 2, "level": "中档", "stem": "题二", "answer": "2", "hint": "想一想"},\n'
           '{"no": 3, "level": "提高", "stem": "题三", "answer": "3", "hint": "想一想"}]}')
    title, items = parse_result(raw, item_count=12)
    assert title == "卷子"
    assert len(items) == 3
    assert "第一行" in items[0]["stem"] and "第二行" in items[0]["stem"]


def test_parse_salvages_truncated_output():
    """8 题被截断（模型输出超长）时，救回前面完整的题，不算整份失败。"""
    from app.ai.assessment import parse_result

    whole = json.dumps(PAPER, ensure_ascii=False)
    cut = whole[:len(whole) * 6 // 10]        # 剩一截，正好切在某道题中间
    title, items = parse_result(cut, item_count=8)
    assert 3 <= len(items) <= 8
    assert all(item["stem"] for item in items)
    assert title.startswith("小学四年级数学") or title.endswith("摸底卷")


def test_parse_rejects_empty_output_with_actionable_message():
    from app.ai.assessment import parse_result

    with pytest.raises(AIError) as exc:
        parse_result("   ", item_count=8)
    assert "一个字都没输出" in str(exc.value)
    assert "题数调小" in str(exc.value)


def test_parse_rejects_prose_without_json():
    from app.ai.assessment import parse_result

    with pytest.raises(AIError) as exc:
        parse_result("这几道题我觉得挺合适的，你看看。", item_count=8)
    assert "没有按要求输出 JSON" in str(exc.value)


def test_print_html_escapes_model_text():
    """模型吐的题干/答案都当文本，不许当标记用。"""
    from app.ai.assessment import render_html

    items = [{
        "no": 1, "level": "基础", "type": "题", "point": "分数",
        "stem": "<script>alert(1)</script>", "options": ["A. <b>粗</b>"],
        "answer": "a<b", "hint": "看 <i>这里</i>",
    }]
    html = render_html(title="<卷>", child_name="小<狗>", grade="四年级",
                       subject="数学", items=items)
    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html
    assert "&lt;卷&gt;" in html and "小&lt;狗&gt;" in html
    assert "一、基础" in html
    assert "作答写在这里" in html


def test_normalise_subject_defaults_and_limits():
    from app.ai.assessment import normalise_subject

    assert normalise_subject(None) == "综合"
    assert normalise_subject("  数学 ") == "数学"
    with pytest.raises(ValueError):
        normalise_subject("科目" * 11)


# ------------------------------------------------------------ 孩子提示词注入边界
def _new_conversation(client, token, child_id):
    resp = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _ask(client, token, conv_id, content="我现在不太想做题"):
    resp = client.post(f"/api/v1/conversations/{conv_id}/messages",
                       headers=auth(token), json={"content": content})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_draft_paper_never_reaches_child_prompt(client, fake_paper, fake_chat):
    token, child_id = _setup(client)
    _generate(client, token, child_id)               # 只是 draft，家长还没点「让他做」
    conv = _new_conversation(client, token, child_id)
    _ask(client, token, conv)

    system = fake_chat.calls[-1][0].content
    assert "摸底卷" not in system


def test_active_paper_reaches_child_prompt_with_guarded_answers(client, fake_paper, fake_chat):
    token, child_id = _setup(client)
    paper = _generate(client, token, child_id).json()
    client.post(f"/api/v1/assessments/{paper['id']}/activate",
                headers=auth(token), json={"active": True})
    conv = _new_conversation(client, token, child_id)
    _ask(client, token, conv, content="我们做点题吧")

    system = fake_chat.calls[-1][0].content
    assert "现在有一份摸底卷" in system
    assert "1 + 1 = ____" in system                  # 题目进提示词
    assert "先接住他那句话" in system                    # 先回应，别急着摆卷子
    # W4：还没开始答题 -> 零答案，连「参考答案」标题都不该出现
    assert "参考答案" not in system
    assert "<答案数据>" not in system
    assert "答案一个字都不能提" in system              # 不许提前报答案


def test_deactivating_removes_paper_from_prompt(client, fake_paper, fake_chat):
    token, child_id = _setup(client)
    paper = _generate(client, token, child_id).json()
    client.post(f"/api/v1/assessments/{paper['id']}/activate",
                headers=auth(token), json={"active": True})
    client.post(f"/api/v1/assessments/{paper['id']}/activate",
                headers=auth(token), json={"active": False})

    conv = _new_conversation(client, token, child_id)
    _ask(client, token, conv)
    assert "摸底卷" not in fake_chat.calls[-1][0].content


def test_prompt_survives_child_without_grade(client, fake_paper, fake_chat, db):
    """没填年级也要能注入（档位落到默认，不炸）。"""
    from app.models.child import ChildProfile

    token = register(client, email="nograde@example.com")
    resp = create_child(client, token, name="小明")       # 建档人顺手拿到聊天三权
    assert resp.status_code == 201, resp.text
    child_id = resp.json()["id"]
    db.query(ChildProfile).filter(ChildProfile.id == uuid.UUID(child_id)).update({"grade": None})
    db.commit()

    paper = _generate(client, token, child_id).json()
    client.post(f"/api/v1/assessments/{paper['id']}/activate",
                headers=auth(token), json={"active": True})
    # 只验提示词这一段：档位落到默认也不许炸
    from app.ai.prompts import build_system_prompt
    from app.api.v1.chat import _assessment_context

    child = db.get(ChildProfile, uuid.UUID(child_id))
    text = build_system_prompt(child, assessment=_assessment_context(db, child))
    assert "现在有一份摸底卷" in text
    assert "陪伴型" in text or "启发型" in text            # 默认档位
