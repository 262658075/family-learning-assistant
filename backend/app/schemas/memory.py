from datetime import datetime
from pydantic import BaseModel, Field


class MemoryProposalResponse(BaseModel):
    id: str | None = Field(default=None, description="保存成功时有编号")
    category: str = Field(description="interest / preference / goal / fact")
    content: str = Field(description="候选记忆内容")
    source_quote: str = Field(description="支持这条记忆的原文片段")
    confidence: float | None = Field(default=None, description="模型置信度 0–1")
    status: str = Field(default="pending", description="入库后一律是 pending")
    saved: bool = Field(description="是否入库")
    reason: str | None = Field(default=None, description="没入库的原因")


class MemoryResponse(BaseModel):
    id: str
    category: str
    content: str
    source_quote: str
    source_message_id: str | None = Field(default=None, description="聊天记忆的来源消息")
    source_attempt_id: str | None = Field(default=None, description="摸底记忆的来源作答")
    source_item_no: int | None = Field(default=None, description="摸底记忆依据的题号")
    source_type: str = Field(default="message", description="message 聊天 / assessment 摸底")
    source_date: str | None = Field(default=None, description="来源发生的时间")
    confidence: float | None
    provenance_type: str = Field(default="model", description="model 模型提炼 / manual 人工纠正")
    corrected_from: str | None = Field(default=None, description="人工纠正时指向被纠正的旧记忆")
    status: str
    proposed_by: str
    created_at: datetime
    reviewed_at: datetime | None = None


class ExtractResult(BaseModel):
    message_id: str
    saved: list[MemoryProposalResponse]
    rejected: list[MemoryProposalResponse]
    ai_error: str | None = Field(default=None, description="模型出错时的中文说明")


class ReviewRequest(BaseModel):
    decision: str = Field(description="accept 或 reject", examples=["accept"])
