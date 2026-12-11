"""会话教学状态（迁移 0026）。

W3 的 `awaiting_answer / processing / retryable` 需要一张按会话唯一的表。
只新增表，不动 `messages` / `conversations` 的任何既有列，也不需要回填：
没有状态行的会话第一次用到时由服务层创建。

并发相关列
----------
- `version`：乐观锁；
- `processing_owner` / `processing_lease_expires_at`：一次只允许一个推进者；
- `pending_answer_seq`：孩子回答的幂等键；
- `queue`：同一会话最多 3 条排队消息（JSON 数组，元素只有 `message_id/seq`）。

降级只删这张新表；既有聊天、试卷、记忆都不受影响。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0026_teaching_state"
down_revision = "0025_identity_names"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "conversation_teaching_states",
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("family_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("child_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False, server_default="none"),
        sa.Column("topic", sa.String(length=200), nullable=True),
        sa.Column("problem_id", sa.String(length=200), nullable=True),
        sa.Column("concept", sa.String(length=80), nullable=True),
        sa.Column("last_question", sa.Text(), nullable=True),
        sa.Column("last_question_seq", sa.Integer(), nullable=True),
        sa.Column("pending_answer_seq", sa.Integer(), nullable=True),
        sa.Column("last_child_answer", sa.Text(), nullable=True),
        sa.Column("failure_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("processing_owner", sa.String(length=64), nullable=True),
        sa.Column("processing_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("processing_lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False,
                  server_default=sa.text("false")),
        sa.Column("queue", postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"],
                                ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["family_id"], ["families.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["child_id"], ["child_profiles.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("conversation_id"),
    )
    op.create_index("ix_conversation_teaching_states_family_id",
                    "conversation_teaching_states", ["family_id"])
    op.create_index("ix_teaching_state_child", "conversation_teaching_states", ["child_id"])
    op.create_index("ix_teaching_state_expires", "conversation_teaching_states", ["expires_at"])


def downgrade():
    op.drop_index("ix_teaching_state_expires", table_name="conversation_teaching_states")
    op.drop_index("ix_teaching_state_child", table_name="conversation_teaching_states")
    op.drop_index("ix_conversation_teaching_states_family_id",
                  table_name="conversation_teaching_states")
    op.drop_table("conversation_teaching_states")
