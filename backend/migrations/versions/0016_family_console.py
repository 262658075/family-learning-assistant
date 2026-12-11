"""家庭后台密码（迁移 0016）。

路由器式的管理后台：全家一个密码，绑一个 owner 账号（审计与权限都要挂人）。
**只加两列，不新建表、不动 users.email 的全局唯一约束** —— 纯增量，邮箱登录与现有数据都不受影响。

回滚（downgrade）会丢掉后台密码，需要重新走一次 /auth/console/setup。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0016_family_console"
down_revision = "0015_access_audit"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("families",
                  sa.Column("console_password_hash", sa.String(255), nullable=True))
    op.add_column("families",
                  sa.Column("console_owner_user_id", postgresql.UUID(as_uuid=True),
                            sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True))


def downgrade():
    op.drop_column("families", "console_owner_user_id")
    op.drop_column("families", "console_password_hash")
