"""家庭邀请码（迁移 0013）。

成员加入必须经邀请：邀请码一次性、有有效期、只能加入指定家庭。
退出/重新加入走 `family_members.left_at` + 新 member 行（v2.0 规则）。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0013_family_invites"
down_revision = "0012_creator_provenance"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "family_invites",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("family_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("families.id", ondelete="CASCADE"), nullable=False),
        sa.Column("code", sa.String(64), nullable=False, unique=True),
        sa.Column("role", sa.String(20), nullable=False, server_default="guardian"),
        sa.Column("created_by", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
        sa.Column("used_by_user_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.CheckConstraint("role IN ('guardian', 'collaborator')", name="ck_invite_role"),
    )
    op.create_index("ix_invite_family", "family_invites", ["family_id"])


def downgrade():
    op.drop_index("ix_invite_family", table_name="family_invites")
    op.drop_table("family_invites")
