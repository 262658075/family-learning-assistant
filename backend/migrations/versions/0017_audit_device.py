"""审计补记设备信息（迁移 0017）。

单家庭部署下全家共用一个后台密码，审计里的 `actor_user_id` 永远是同一个家庭管理员。
补救是记设备：`client_ip` + `user_agent`，做到「不分人、但分设备」（见 §13 / §15.5）。

两列都可空：后台任务、脚本直调没有请求上下文，旧数据也没有。
回滚会丢掉设备信息，不影响审计本身。
"""
from alembic import op
import sqlalchemy as sa

revision = "0017_audit_device"
down_revision = "0016_family_console"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("access_audit_logs",
                  sa.Column("client_ip", sa.String(64), nullable=True))
    op.add_column("access_audit_logs",
                  sa.Column("user_agent", sa.String(500), nullable=True))


def downgrade():
    op.drop_column("access_audit_logs", "user_agent")
    op.drop_column("access_audit_logs", "client_ip")
