from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field

from app.core.password_policy import ADULT_PASSWORD_MIN, CONSOLE_PASSWORD_MIN


class RegisterRequest(BaseModel):
    email: EmailStr = Field(description="家长邮箱，登录用", examples=["parent@example.com"])
    password: str = Field(min_length=ADULT_PASSWORD_MIN, max_length=128,
                          description=f"密码，至少 {ADULT_PASSWORD_MIN} 位",
                          examples=["LocalOnly-ChangeThis123!"])
    display_name: str = Field(min_length=1, max_length=100,
                              description="你的显示名字", examples=["家长"])
    family_name: str = Field(min_length=1, max_length=120,
                             description="家庭名称，注册时自动创建", examples=["我家"])

class LoginRequest(BaseModel):
    # 允许只输名字：孩子账号形如「名字@kid.local」，家��端也可以只打名字
    email: str = Field(min_length=1, max_length=254,
                       description="邮箱，或孩子/家长的账号名",
                       examples=["parent@example.com", "小明"])
    password: str = Field(min_length=1, max_length=128, description="密码")

class TokenResponse(BaseModel):
    access_token: str = Field(description="访问令牌。点右上角 Authorize 把它粘进去，后续接口都靠它")
    token_type: str = Field(default="bearer", description="令牌类型，固定是 bearer")
    expires_in: int = Field(description="多少秒后过期（默认 3600 秒 = 1 小时）")

class UserResponse(BaseModel):
    id: str = Field(description="账号编号")
    # 孩子账号是「名字@kid.local」，@kid.local 属保留域名，不能用 EmailStr 校验
    email: str = Field(description="登录账号（邮箱或孩子账号名）")
    display_name: str = Field(description="显示名字")


# ---------- 家庭后台（路由器式，12-07）----------

class ConsoleSetupRequest(BaseModel):
    password: str = Field(min_length=CONSOLE_PASSWORD_MIN, max_length=128,
                          description=f"家庭后台密码，至少 {CONSOLE_PASSWORD_MIN} 位。全家共用这一个",
                          examples=["Family-Console-2026!"])
    family_name: str | None = Field(default=None, max_length=120,
                                    description="家庭名字。没有家庭时用于新建（默认「我的家」）；"
                                                "已有家庭时填了就把那个家庭改成这个名字")
    family_id: UUID | None = Field(default=None,
                                   description="库里存在多个家庭时，必须指定后台绑到哪一个；"
                                                "只有一个家庭时可以不填（自动绑它）")


class ConsoleFamilyChoice(BaseModel):
    """设置后台密码时的候选家庭（只在还没设置过后台密码时可见）。"""
    id: UUID = Field(description="家庭编号，设置时把它作为 family_id 传回来")
    name: str = Field(description="家庭名字")
    parent_name: str | None = Field(default=None, description="这个家庭里第一个家长的显示名字（没有家长就是空）")
    members: int = Field(description="成员数（含孩子）")
    children: int = Field(description="孩子数")
    created_at: datetime = Field(description="创建时间")


class ConsoleFamilyListResponse(BaseModel):
    families: list[ConsoleFamilyChoice] = Field(description="候选家庭，按创建时间从早到晚")


class ConsoleLoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=128, description="家庭后台密码")


class ConsolePasswordChangeRequest(BaseModel):
    old_password: str = Field(min_length=1, max_length=128, description="现在的后台密码")
    new_password: str = Field(min_length=CONSOLE_PASSWORD_MIN, max_length=128,
                              description=f"新的后台密码，至少 {CONSOLE_PASSWORD_MIN} 位")


class ConsoleStatusResponse(BaseModel):
    configured: bool = Field(description="true=后台密码已设置（前端显示登录框）；false=还没设置（显示设置框）")


# ---------- 模型与密钥（batch 40）----------

class AISettingsResponse(BaseModel):
    """当前生效的模型配置。**密钥永远只回掩码，不回明文。**"""
    provider: str = Field(description="模型供应商，目前固定 ark")
    base_url: str = Field(description="接口地址")
    model: str = Field(description="模型名")
    has_key: bool = Field(description="是否已经配了密钥")
    key_masked: str | None = Field(default=None, description="密钥掩码（只留后 4 位），没配就是空")
    source: str = Field(description="配置来源：database=家长后台改过；env=沿用 .env 默认值")
    updated_at: datetime | None = Field(default=None, description="最近一次在后台修改的时间")
    suggested_models: list[str] = Field(default_factory=list, description="候选模型名，也可以手动填别的")


class AISettingsUpdateRequest(BaseModel):
    provider: str | None = Field(default=None, max_length=20,
                                 description="模型供应商：ark（火山方舟）或 deepseek；留空表示不改")
    model: str = Field(min_length=1, max_length=120, description="模型名")
    base_url: str | None = Field(default=None, max_length=300,
                                 description="接口地址；留空表示不改")
    api_key: str | None = Field(default=None, max_length=300,
                                description="密钥；**留空表示不改**（页面上不会显示原密钥）")


class AISettingsTestRequest(BaseModel):
    model: str | None = Field(default=None, max_length=120, description="要测的模型名；留空用已保存的")
    base_url: str | None = Field(default=None, max_length=300, description="要测的接口地址；留空用已保存的")
    api_key: str | None = Field(default=None, max_length=300, description="要测的密钥；留空用已保存的")


class AISettingsTestResponse(BaseModel):
    ok: bool = Field(description="连上了没有")
    message: str = Field(description="人话结果")
    kind: str | None = Field(default=None, description="失败类型：auth / timeout / rate_limit / upstream / not_configured")
    model: str | None = Field(default=None, description="模型自己报的模型名（成功时）")
