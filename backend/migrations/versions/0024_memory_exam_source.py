"""记忆候选支持摸底来源（迁移 0024）。

背景
----
顾问草案 v0.1 要求「摸底结果以模型提案 + 家长审核进既有记忆层」。既有
`memory_events` 只允许挂聊天消息，但摸底没有「孩子原话」可引用。这里做**最小扩展**：

- `source_message_id` 允许为空（聊天提案仍然必填，服务层照旧校验）；
- 新增 `source_attempt_id` / `source_item_no`：指向真实作答轮次和题号；
  外键用 `ON DELETE CASCADE`（作答轮次真被删掉时，依赖它的记忆也一起消失，
  不能留下一条没有来源、却仍被聊天读取的「幽灵记忆」）；
- 新增约束「至少有一个来源」，以及 `(source_attempt_id, category, content)` 唯一，
  防止同一轮摸底反复提同一条。

`provenance_type` 不变：摸底候选仍由模型提出（`model`），区分来源靠 `source_attempt_id`。
 `source_quote` 由服务端从题干/孩子作答/判定拼出，**不信模型自填的引用**。

降级会删掉「摸底来源」的记忆行——旧 schema 无法表达没有消息来源的记忆；
聊天来源的记忆不受影响。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0024_memory_exam_source"
down_revision = "0023_assessment_attempts"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column("memory_events", "source_message_id",
                    existing_type=postgresql.UUID(as_uuid=True), nullable=True)
    op.add_column("memory_events", sa.Column(
        "source_attempt_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("memory_events", sa.Column(
        "source_item_no", sa.Integer(), nullable=True))

    op.create_foreign_key(
        "fk_memory_events_source_attempt", "memory_events", "assessment_attempts",
        ["source_attempt_id"], ["id"], ondelete="CASCADE")
    op.create_index("ix_memory_events_source_attempt_id", "memory_events",
                    ["source_attempt_id"])
    op.create_unique_constraint(
        "uq_memory_attempt_category_content", "memory_events",
        ["source_attempt_id", "category", "content"])
    op.create_check_constraint(
        "ck_memory_has_source", "memory_events",
        "source_message_id IS NOT NULL OR source_attempt_id IS NOT NULL")


def downgrade():
    # 旧 schema 表达不了摸底记忆；降级前只删这类行，聊天记忆原样保留。
    op.execute("DELETE FROM memory_events WHERE source_attempt_id IS NOT NULL")
    op.drop_constraint("ck_memory_has_source", "memory_events", type_="check")
    op.drop_constraint("uq_memory_attempt_category_content", "memory_events",
                       type_="unique")
    op.drop_index("ix_memory_events_source_attempt_id", table_name="memory_events")
    op.drop_constraint("fk_memory_events_source_attempt", "memory_events",
                       type_="foreignkey")
    op.drop_column("memory_events", "source_item_no")
    op.drop_column("memory_events", "source_attempt_id")
    op.alter_column("memory_events", "source_message_id",
                    existing_type=postgresql.UUID(as_uuid=True), nullable=False)
