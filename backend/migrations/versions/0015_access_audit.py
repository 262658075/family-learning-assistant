"""敏感数据访问审计表（迁移 0015）。

只记「谁、对哪个孩子、什么操作、结果、依据、时间」，**不记录聊天/记忆正文**。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0015_access_audit"
down_revision = "0014_token_version"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "access_audit_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("family_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("families.id", ondelete="CASCADE"), nullable=False),
        sa.Column("child_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("child_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("target_type", sa.String(40), nullable=False),
        sa.Column("target_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("authorization_basis", sa.String(20), nullable=True),
        sa.Column("result", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("ix_audit_child_time", "access_audit_logs", ["child_id", "created_at"])
    op.create_index("ix_audit_actor_time", "access_audit_logs", ["actor_user_id", "created_at"])


def downgrade():
    op.drop_index("ix_audit_actor_time", table_name="access_audit_logs")
    op.drop_index("ix_audit_child_time", table_name="access_audit_logs")
    op.drop_table("access_audit_logs")
