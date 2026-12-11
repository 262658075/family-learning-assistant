from sqlalchemy.orm import DeclarativeBase

class Base(DeclarativeBase):
    pass

from app.models.user import User
from app.models.family import Family, FamilyMember
from app.models.child import ChildProfile
from app.models.conversation import Conversation, Message
from app.models.memory import MemoryEvent
from app.models.child_permission import (  # noqa: E402,F401
    ChildPermissionEvent,
    ChildPermissionGrant,
)
# 模型与密钥配置（batch 40）：单行配置表 + 只追加事件表
from app.models.ai_settings import (  # noqa: E402,F401
    AiSettings,
    AiSettingsEvent,
)
# 审计三张表也挂进 metadata：测试用 Base.metadata.create_all / TRUNCATE 都要看得到它们
from app.models.access_audit import (  # noqa: E402,F401
    AccessAuditLog,
    AuditChainHead,
    AuditRetentionAnchor,
)
# 摸底试卷（batch 49）：家长出的卷子，孩子只通过助理来用
from app.models.assessment import Assessment  # noqa: E402,F401
# 摸底考核（batch 50）：作答、阅卷、知识点轨迹、冷却设置
from app.models.exam import (  # noqa: E402,F401
    AssessmentAttempt,
    AssessmentSettings,
    AttemptAnswer,
    KnowledgeEvent,
    KnowledgeState,
)
# 教学门（W3）：会话级教学状态 / 租约 / 排队
from app.models.teaching import ConversationTeachingState  # noqa: E402,F401
# T1/T2：一次 AI 调用一行的 prompt / raw response trace
from app.models.trace import AiTrace  # noqa: E402,F401
