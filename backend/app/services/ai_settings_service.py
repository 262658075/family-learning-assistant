"""模型与密钥配置：加密存储 + 进程内缓存 + 保存即生效。

设计要点
--------
1. **密钥永不回显**：库里只存 Fernet 密文，接口只回掩码（后 4 位）。
   加密密钥从 `JWT_SECRET` 派生 —— 不引入第二个要保管的秘密。
2. **改完立即生效**：模型路由不每次查库，而是读这里的进程内缓存；
   后台保存时刷新缓存 + 清掉已缓存的 provider，下一条消息就用新配置。
3. **没有配置行就回退 `.env`**：老机器升级上来什么都不用改，后台一保存才建行。
4. **只改模型名不会把密钥弄丢**：建行时如果没填密钥，就用当前生效的密钥（.env 里的）兜底。
"""
from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.ai_settings import AiSettings, AiSettingsEvent

# 候选模型名：全部是本仓库实际用过的配置，不凭空编造 ID；也可以在页面上手动填别的
SUGGESTED_MODELS: list[str] = [
    "ark-code-latest",                  # 火山计划接口别名（.env 当前在用）
    "doubao-seed-2-1-lite-260915",      # 该别名实际服务到的模型
    "doubao-seed-2-0-lite-260428",      # config.py 里的默认值
]


class AiSettingsError(Exception):
    """配置层出错（例如旧密文解不开）。"""


@dataclass(frozen=True)
class AIConfig:
    provider: str
    api_key: str
    base_url: str
    model: str
    source: str          # "database" | "env"

    def fingerprint(self) -> str:
        """给 provider 缓存当键用：配置变了就重建 provider。"""
        raw = "|".join([self.provider, self.base_url, self.model, self.api_key])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @classmethod
    def from_env(cls) -> "AIConfig":
        provider = (settings.ai_provider or "ark").strip().lower()
        if provider == "deepseek":
            return cls(
                provider=provider,
                api_key=settings.deepseek_api_key or "",
                base_url=settings.deepseek_base_url or "",
                model=settings.deepseek_model or "",
                source="env",
            )
        return cls(
            provider=provider,
            api_key=settings.ark_api_key or "",
            base_url=settings.ark_base_url or "",
            model=settings.ark_model or "",
            source="env",
        )


# ---------- 加密 ----------

def _fernet() -> Fernet:
    seed = hashlib.sha256(
        ("companion-ai-settings/v1:" + settings.jwt_secret).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(seed))


def encrypt_key(plain: str) -> str:
    return _fernet().encrypt(plain.encode("utf-8")).decode("ascii")


def decrypt_key(cipher: str) -> str:
    try:
        return _fernet().decrypt(cipher.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise AiSettingsError(
            "已保存的模型密钥解不开：JWT_SECRET 换过之后旧密文就失效了，请重新填一次密钥"
        ) from exc


def mask_key(plain: str) -> str | None:
    """只留后 4 位。空密钥返回 None。"""
    if not plain:
        return None
    tail = plain[-4:]
    return "•" * 8 + tail


# ---------- 进程内缓存 ----------

_cache: AIConfig | None = None
_bootstrapped = False


def _row_to_config(row: AiSettings) -> AIConfig:
    key = decrypt_key(row.api_key_cipher) if row.api_key_cipher else ""
    return AIConfig(provider=row.provider, api_key=key, base_url=row.base_url,
                    model=row.model, source="database")


def load_from_db(db: Session) -> AIConfig | None:
    row = db.get(AiSettings, 1)
    return _row_to_config(row) if row is not None else None


def refresh_cache(db: Session) -> AIConfig:
    """读库并刷新进程内缓存；返回当前生效配置（没有行就回退 .env）。"""
    global _cache, _bootstrapped
    _bootstrapped = True
    try:
        _cache = load_from_db(db)
    except AiSettingsError:
        # 密文解不开时不能让整个后台都打不开：回退 .env，让家长能进来重填
        _cache = None
        raise
    return _cache or AIConfig.from_env()


def get_effective_config() -> AIConfig:
    """模型路由用：进程内缓存优先，没有就回退 .env。

    第一次调用会读一次库；读不到（表还没建、库连不上）就回退 .env，整个进程只试一次，
    免得每条消息都去撞一次库。
    """
    global _cache, _bootstrapped
    if not _bootstrapped:
        _bootstrapped = True
        try:
            from app.core.database import SessionLocal
            with SessionLocal() as db:
                _cache = load_from_db(db)
        except Exception:
            _cache = None
    return _cache or AIConfig.from_env()


def reset_cache() -> None:
    """测试用：清掉缓存，让下次重新读。"""
    global _cache, _bootstrapped
    _cache = None
    _bootstrapped = False


# ---------- 写入 ----------

def save(db: Session, *, model: str, base_url: str | None, api_key: str | None,
         actor_id, provider: str | None = None) -> tuple[AIConfig, list[str]]:
    """保存配置并写一条只追加事件。返回（生效配置，改了哪些字段）。"""
    row = db.get(AiSettings, 1)
    current = get_effective_config()
    changed: list[str] = []

    if row is None:
        # 建行：没填密钥就用当前生效的密钥兜底，避免「只改模型名」把密钥弄丢
        seed_key = api_key or current.api_key
        row = AiSettings(
            id=1,
            provider=(provider or current.provider or "ark").strip().lower(),
            base_url=(base_url or current.base_url),
            model=model,
            api_key_cipher=encrypt_key(seed_key) if seed_key else None,
            updated_by_user_id=actor_id,
        )
        db.add(row)
        changed = ["created", "model"]
        if base_url:
            changed.append("base_url")
        if api_key:
            changed.append("api_key")
    else:
        if row.model != model:
            row.model = model
            changed.append("model")
        if base_url and row.base_url != base_url:
            row.base_url = base_url
            changed.append("base_url")
        if api_key:
            row.api_key_cipher = encrypt_key(api_key)
            changed.append("api_key")
        row.updated_by_user_id = actor_id

    db.add(AiSettingsEvent(
        actor_user_id=actor_id, action="update",
        detail=json.dumps({"changed": changed}, ensure_ascii=False),
    ))
    db.commit()
    return refresh_cache(db), changed


def record_test(db: Session, *, actor_id, ok: bool, detail: str) -> None:
    """记一次连通性测试结果（只追加；不记密钥）。"""
    db.add(AiSettingsEvent(
        actor_user_id=actor_id,
        action="test_ok" if ok else "test_fail",
        detail=(detail or "")[:500],
    ))
    db.commit()
