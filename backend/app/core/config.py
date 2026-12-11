from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 示例值 / 常见弱密钥：出现在这里说明没改，直接拒绝启动
_PLACEHOLDER_SECRETS = {
    "replace_with_at_least_32_random_bytes",
    "changeme",
    "change_me",
    "secret",
    "your_secret_key",
}

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    app_env: str = "development"
    database_url: str
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    cors_origins: str = "http://localhost:3000"

    # ---- AI 模型层：可换服务商，业务代码不碰具体供应商 ----
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com/v1"
    deepseek_model: str = "deepseek-chat"
    ai_provider: str = "ark"              # 目前支持 ark；以后加 openai / deepseek 等只需加一个 provider 文件
    ai_temperature: float = 0.6
    ai_max_tokens: int = 800
    ai_timeout_seconds: float = 60.0
    ai_history_limit: int = 20
    # T1/T2：默认 off；只在测试/排障环境显式打开，TTL 7 天。
    ai_trace_enabled: bool = False
    # 每条孩子消息后是否自动提炼记忆候选（成本：每条多一次模型调用）
    auto_memory_proposal: bool = False            # 每次带多少条历史进上下文（省费用、控长度）
    ark_api_key: str = ""                 # 只从环境变量 / .env 读，绝不写进代码
    ark_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"
    ark_model: str = "doubao-seed-2-0-lite-260428"

    @property
    def cors_origin_list(self) -> list[str]:
        return [x.strip() for x in self.cors_origins.split(",") if x.strip()]

    @field_validator("jwt_secret")
    @classmethod
    def _validate_jwt_secret(cls, value: str) -> str:
        if len(value) < 32:
            raise ValueError(
                "JWT_SECRET 至少 32 个字符；生成方式：python scripts/generate_secret.py"
            )
        if value.strip().lower() in _PLACEHOLDER_SECRETS:
            raise ValueError("JWT_SECRET 还是 .env.example 里的示例值，必须换成随机生成的值")
        return value

settings = Settings()
