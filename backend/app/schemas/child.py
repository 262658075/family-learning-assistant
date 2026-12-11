from datetime import datetime
from pydantic import BaseModel, Field

from app.core.password_policy import CHILD_PASSWORD_MIN


class ChildCreate(BaseModel):
    display_name: str = Field(min_length=1, max_length=100,
                              description="孩子的名字或称呼", examples=["小宇"])
    grade: str | None = Field(default=None, max_length=30,
                              description="年级，随便写，例如「小学四年级」「初一」「高一」",
                              examples=["小学四年级"])
    preferred_language: str = Field(default="zh-CN", max_length=20,
                                    description="孩子习惯的语言", examples=["zh-CN"])
    child_email: str | None = Field(default=None, max_length=255,
                                    description="可选：给孩子建一个登录账号（邮箱）。填了才能让孩子自己登录")
    child_password: str | None = Field(default=None, min_length=CHILD_PASSWORD_MIN, max_length=128,
                                       description=f"孩子账号的初始密码，至少 {CHILD_PASSWORD_MIN} 位；与 child_email 一起填")

class ChildResponse(BaseModel):
    id: str = Field(description="孩子编号，将来所有跟这个孩子相关的数据都挂在这个编号上")
    display_name: str = Field(description="孩子的名字或称呼")
    grade: str | None = Field(default=None, description="年级")
    preferred_language: str = Field(description="孩子习惯的语言")
    created_at: datetime = Field(description="创建时间（UTC）")
    stage: str = Field(description="自动判定的年龄阶段（primary_low/primary_high/middle/high）")
    stage_label: str = Field(description="阶段中文名，例如「高中 · 研究伙伴型」")
    child_login: str | None = Field(default=None, description="孩子登录账号（仅创建时返回）")
    child_initial_password: str | None = Field(default=None, description="孩子初始密码（仅默认生成时返回）")
