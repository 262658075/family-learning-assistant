"""模型适配层：业务代码只认这里的接口，不认任何一家的地址和参数。

换供应商 = 加一个 providers/xxx.py + 改 .env 里的 AI_PROVIDER，
业务代码、数据库、记忆系统都不用动。
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class ChatMessage:
    role: str      # user / assistant / system
    content: str


@dataclass
class ChatResult:
    content: str                 # 已 strip，业务逻辑用这一份
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    # T2：provider 边界的原文（strip 之前）与结束原因；旧 provider 可留空。
    raw_content: str | None = None
    finish_reason: str | None = None


class AIError(Exception):
    """模型层出错。kind 用来让上层翻成人话：

    not_configured → 还没配密钥
    auth           → 密钥无效
    rate_limit     → 调用太频繁 / 额度用完
    timeout        → 模型太久没回
    upstream       → 对方服务出错
    unknown        → 其它
    """

    def __init__(self, message: str, *, kind: str = "unknown"):
        super().__init__(message)
        self.kind = kind


class AIProvider(ABC):
    name: str = "base"

    @abstractmethod
    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        temperature: float = 0.6,
        max_tokens: int = 800,
    ) -> ChatResult:
        """给一串消息，返回一条回复。出错请抛 AIError。"""
