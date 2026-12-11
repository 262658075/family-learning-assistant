"""T2 provider 边界：原文不被 strip 吃掉，finish_reason 必须保留。"""
import asyncio

from app.ai.base import ChatMessage
from app.ai.providers.ark import ArkProvider
from app.ai.providers.deepseek import DeepSeekProvider


class _Resp:
    status_code = 200

    def __init__(self, content, finish_reason="length"):
        self._content = content
        self._finish = finish_reason

    def json(self):
        return {
            "model": "route-model",
            "choices": [{"message": {"content": self._content},
                         "finish_reason": self._finish}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4},
        }


class _Client:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, *args, **kwargs):
        return self._resp


def test_ark_preserves_raw_and_finish_reason(monkeypatch):
    import app.ai.providers.ark as ark
    monkeypatch.setattr(ark.httpx, "AsyncClient",
                        lambda **kw: _Client(_Resp("  原文  ", "length")))
    provider = ArkProvider(api_key="k", base_url="http://x", model="m")
    result = asyncio.run(provider.chat([ChatMessage(role="user", content="hi")]))
    assert result.content == "原文"
    assert result.raw_content == "  原文  "
    assert result.finish_reason == "length"


def test_deepseek_preserves_raw_and_finish_reason(monkeypatch):
    import app.ai.providers.deepseek as deepseek
    monkeypatch.setattr(deepseek.httpx, "AsyncClient",
                        lambda **kw: _Client(_Resp("  raw  ", "stop")))
    provider = DeepSeekProvider(api_key="k", base_url="http://x", model="m")
    result = asyncio.run(provider.chat([ChatMessage(role="user", content="hi")]))
    assert result.content == "raw"
    assert result.raw_content == "  raw  "
    assert result.finish_reason == "stop"
