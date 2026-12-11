"""会话版本 + 邀请码摘要（迁移 0014，第十批审查）。

1. `users.token_version`：JWT 里带版本号，重置密码/停用/恢复时递增，
   旧 Token 立即失效（不再只靠 is_active）。
2. `family_invites` 只存 `code_hash`（SHA-256），不存明文；加 `revoked_at` 支持撤销。
"""
from alembic import op
import sqlalchemy as sa

revision = "0014_token_version"
down_revision = "0013_family_invites"
branch_labels = None
depends_on = None


def upgrade():
    # ---- 1. 会话版本 ----
    op.add_column("users", sa.Column("token_version", sa.Integer(), nullable=False,
                                     server_default="1"))

    # ---- 2. 邀请码只存摘要 ----
    op.add_column("family_invites", sa.Column("code_hash", sa.String(64), nullable=True))
    op.add_column("family_invites", sa.Column("revoked_at", sa.DateTime(timezone=True),
                                              nullable=True))
    op.execute("""
        UPDATE family_invites
           SET code_hash = encode(sha256(convert_to(code, 'UTF8')), 'hex')
         WHERE code_hash IS NULL
    """)
    op.alter_column("family_invites", "code_hash", nullable=False)
    op.create_unique_constraint("uq_invite_code_hash", "family_invites", ["code_hash"])
    op.drop_column("family_invites", "code")


def downgrade():
    # 明文码无法从摘要恢复：降级只恢复列结构，旧码全部作废（清空）
    op.execute("DELETE FROM family_invites")
    op.add_column("family_invites", sa.Column("code", sa.String(64), nullable=True))
    op.drop_constraint("uq_invite_code_hash", "family_invites", type_="unique")
    op.drop_column("family_invites", "revoked_at")
    op.drop_column("family_invites", "code_hash")
    op.drop_column("users", "token_version")
