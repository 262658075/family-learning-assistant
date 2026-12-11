"""按配置选一个模型供应商。

以后要加 DeepSeek / OpenAI / 本地模型：写一个 provider 文件，在这里多加一个分支，
再把配置（.env 或家长后台「模型与密钥」）改掉即可。业务代码完全不用动。

配置来源（batch 40 起）：优先家长后台存在数据库里的配置，没有就回退 `.env`。
`get_provider()` 保持**零参**调用 —— 业务代码和测试替身都不用改。
"""
from app.ai.base import AIError, AIProvider
from app.ai.providers.ark import ArkProvider
from app.ai.providers.deepseek import DeepSeekProvider
from app.core.config import settings
from app.services.ai_settings_service import AIConfig, get_effective_config

_provider: AIProvider | None = None
_provider_key: str | None = None


def build_provider(cfg: AIConfig | None = None) -> AIProvider:
    cfg = cfg or get_effective_config()
    name = (cfg.provider or "").strip().lower()

    if name == "ark":
        if not cfg.api_key:
            raise AIError(
                "还没配置模型密钥：请在家长后台「模型与密钥」里填（或在 .env 里设置 ARK_API_KEY）",
                kind="not_configured",
            )
        return ArkProvider(
            api_key=cfg.api_key,
            base_url=cfg.base_url,
            model=cfg.model,
            timeout=settings.ai_timeout_seconds,
        )

    if name == "deepseek":
        if not cfg.api_key:
            raise AIError(
                "还没配置 DeepSeek 密钥：请在家长后台「模型与密钥」里填（或在 .env 里设置 DEEPSEEK_API_KEY）",
                kind="not_configured",
            )
        return DeepSeekProvider(
            api_key=cfg.api_key,
            base_url=cfg.base_url,
            model=cfg.model,
            timeout=settings.ai_timeout_seconds,
        )

    raise AIError(f"不认识的模型供应商：{name}（支持 ark / deepseek）", kind="not_configured")


def get_provider() -> AIProvider:
    """进程内复用同一个 provider（无状态，安全）。

    缓存键是配置的指纹：后台改完模型/密钥，下一条消息就会重建 provider，
    不需要重启容器，也不依赖「有没有人记得清缓存」。
    """
    global _provider, _provider_key
    cfg = get_effective_config()
    key = cfg.fingerprint()
    if _provider is None or _provider_key != key:
        _provider = build_provider(cfg)
        _provider_key = key
    return _provider


def reset_provider() -> None:
    """清掉缓存，让下次重新读配置（保存配置后 / 测试用）。"""
    global _provider, _provider_key
    _provider = None
    _provider_key = None
