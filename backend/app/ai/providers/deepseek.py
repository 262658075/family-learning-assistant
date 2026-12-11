"""DeepSeek 适配器。

DeepSeek 的 API 和 OpenAI 兼容（`/chat/completions`），所以和 ark.py 几乎一样：
拼请求、认响应、把错误翻译成 AIError。密钥只从配置读。

配置（二选一，后者优先）：
- `.env`：`AI_PROVIDER=deepseek` + `DEEPSEEK_API_KEY=sk-…`
- 家长后台「模型与密钥」：provider 选 DeepSeek，填 key

地址默认 `https://api.deepseek.com/v1`，模型默认 `deepseek-chat`。
"""
import httpx

from app.ai.base import AIError, AIProvider, ChatMessage, ChatResult

DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"


class DeepSeekProvider(AIProvider):
    name = "deepseek"

    def __init__(self, *, api_key: str, base_url: str = DEFAULT_BASE_URL,
                 model: str = DEFAULT_MODEL, timeout: float = 60.0):
        self._api_key = api_key
        self._base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._model = model or DEFAULT_MODEL
        self._timeout = timeout

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        temperature: float = 0.6,
        max_tokens: int = 800,
        thinking: bool = False,
    ) -> ChatResult:
        payload = {
            "model": self._model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        # 2026-12-08 实测：带思考 3.51s，关掉 2.15s（省 1.4s）。
        # 语音陪聊场景不需要模型先想 556 个字，所以默认关；出题/阅卷要思考时传 thinking=True。
        if not thinking:
            payload["thinking"] = {"type": "disabled"}
        url = f"{self._base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException:
            raise AIError("模型太久没回话（超时）", kind="timeout")
        except httpx.HTTPError as exc:
            raise AIError(f"连不上模型服务：{exc.__class__.__name__}", kind="upstream")

        if resp.status_code in (401, 403):
            raise AIError("模型密钥无效或没有权限", kind="auth")
        if resp.status_code == 402:
            raise AIError("账号余额不足，请充值后再用", kind="rate_limit")
        if resp.status_code == 429:
            raise AIError("调用太频繁或额度用完了", kind="rate_limit")
        if resp.status_code >= 400:
            detail = ""
            try:
                body = resp.json()
                detail = str(body.get("error") or body)[:300]
            except Exception:
                detail = resp.text[:300]
            raise AIError(f"模型服务返回 {resp.status_code}：{detail}", kind="upstream")

        try:
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError) as exc:
            raise AIError("模型返回的格式看不懂", kind="upstream") from exc

        usage = data.get("usage") or {}
        choice_obj = data["choices"][0]
        return ChatResult(
            content=(content or "").strip(),
            model=data.get("model") or self._model,
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            raw_content=content or "",
            finish_reason=choice_obj.get("finish_reason"),
        )
