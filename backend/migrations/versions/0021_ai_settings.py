"""模型与密钥配置（迁移 0021）。

两张表
------
- `ai_settings`：**单行表**（`id` 只能是 1）。全机一份模型配置，密钥存 Fernet 密文。
  没有这一行 = 沿用 `.env`；家长后台保存过一次之后 = 以库为准。
- `ai_settings_events`：配置变更与连通性测试的**只追加**事件。

为什么事件不写审计表
--------------------
`access_audit_logs.family_id` / `child_id` 是 NOT NULL，而「改模型密钥」是全机事件，
不属于任何家庭或孩子。硬塞就得伪造 family_id，等于把审计链语义弄脏。

回滚
----
先删触发器与函数，再删两张表。删掉 `ai_settings` 后系统回退到 `.env` 配置
（后台页会显示「来源：.env 默认值」），不会因为缺表而报错。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0021_ai_settings"
down_revision = "0020_audit_no_fk"
branch_labels = None
depends_on = None

_TRIGGER_FN = """
CREATE OR REPLACE FUNCTION ai_settings_events_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'ai_settings_events 只允许追加（% 被拒绝）', TG_OP;
END;
$$ LANGUAGE plpgsql;
"""

_TRIGGER = """
CREATE TRIGGER trg_ai_settings_events_append_only
BEFORE UPDATE OR DELETE ON ai_settings_events
FOR EACH ROW EXECUTE FUNCTION ai_settings_events_append_only();
"""


def upgrade():
    op.create_table(
        "ai_settings",
        sa.Column("id", sa.Integer(), primary_key=True, server_default=sa.text("1")),
        sa.Column("provider", sa.String(40), nullable=False, server_default="ark"),
        sa.Column("base_url", sa.String(300), nullable=False),
        sa.Column("model", sa.String(120), nullable=False),
        sa.Column("api_key_cipher", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.ForeignKeyConstraint(["updated_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.CheckConstraint("id = 1", name="ck_ai_settings_singleton"),
    )

    op.create_table(
        "ai_settings_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.CheckConstraint("action IN ('update', 'test_ok', 'test_fail')",
                           name="ck_ai_settings_events_action"),
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(sa.text(_TRIGGER_FN))
        op.execute(sa.text(_TRIGGER))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(sa.text(
            "DROP TRIGGER IF EXISTS trg_ai_settings_events_append_only "
            "ON ai_settings_events"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS ai_settings_events_append_only()"))
    op.drop_table("ai_settings_events")
    op.drop_table("ai_settings")
