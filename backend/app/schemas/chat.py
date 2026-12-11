from datetime import datetime
from pydantic import BaseModel, Field


class ConversationCreate(BaseModel):
    title: str | None = Field(default=None, max_length=200,
                              description="会话标题，可以不填，默认用日期")
    opening_message: str | None = Field(default=None, max_length=4000,
                                        description="可选：建会话的同时说第一句话")


class ConversationResponse(BaseModel):
    id: str = Field(description="会话编号")
    child_id: str = Field(description="这个会话属于哪个孩子")
    title: str | None = Field(default=None, description="会话标题")
    created_at: datetime = Field(description="创建时间")


class MessageCreate(BaseModel):
    content: str = Field(min_length=1, max_length=4000,
                         description="孩子说的话",
                         examples=["为什么除以二分之一等于乘以二？"])


class MessageResponse(BaseModel):
    id: str = Field(description="消息编号")
    role: str = Field(description="user = 孩子说的；assistant = 助理说的")
    content: str = Field(description="内容")
    model_name: str | None = Field(default=None, description="这条回复是哪个模型生成的")
    created_at: datetime = Field(description="时间")


class ChatResponse(BaseModel):
    conversation_id: str = Field(description="会话编号")
    user_message: MessageResponse = Field(description="你这条消息（已经存下来了）")
    assistant_message: MessageResponse | None = Field(
        default=None, description="助理的回复。模型出错时为空，但上面那条消息一定存下来了")
    ai_error: str | None = Field(default=None, description="模型出错时的中文说明")
