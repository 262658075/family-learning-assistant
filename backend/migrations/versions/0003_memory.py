"""记忆事件表（冻结设计见 docs/MEMORY-DESIGN.md）。

要点：入库一律 pending；来源必须真实且同家庭同孩子；rejected/superseded 不删。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0003_memory"
down_revision = "0002_chat"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "memory_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("family_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("families.id", ondelete="CASCADE"), nullable=False),
        sa.Column("child_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("child_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("category", sa.String(40), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("source_message_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("messages.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_quote", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Numeric(4, 3)),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("proposed_by", sa.String(100), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.Column("reviewed_by", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("superseded_by", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("memory_events.id", ondelete="SET NULL")),
        sa.CheckConstraint("category IN ('interest', 'preference', 'goal', 'fact')",
                           name="ck_memory_category"),
        sa.CheckConstraint("status IN ('pending', 'accepted', 'rejected', 'superseded')",
                           name="ck_memory_status"),
        sa.CheckConstraint("confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
                           name="ck_memory_confidence"),
        sa.UniqueConstraint("source_message_id", "category", "content",
                            name="uq_memory_source_category_content"),
    )
    op.create_index("ix_memory_events_family_id", "memory_events", ["family_id"])
    op.create_index("ix_memory_events_child_id", "memory_events", ["child_id"])
    op.create_index("ix_memory_events_source_message_id", "memory_events", ["source_message_id"])
    op.create_index("ix_memory_child_status", "memory_events", ["child_id", "status"])


def downgrade():
    op.drop_index("ix_memory_child_status", table_name="memory_events")
    op.drop_index("ix_memory_events_source_message_id", table_name="memory_events")
    op.drop_index("ix_memory_events_child_id", table_name="memory_events")
    op.drop_index("ix_memory_events_family_id", table_name="memory_events")
    op.drop_table("memory_events")
