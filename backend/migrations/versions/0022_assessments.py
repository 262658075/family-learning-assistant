"""摸底试卷（迁移 0022）。

一张表 `assessments`：
- 家长在后台生成（`draft`），决定让孩子做（`active`），做完或不想做就归档（`archived`）；
- 孩子那边不导出文件，助理从这张表里取**当前 active 那一份**，一题一题带；
- 答案在 `items` 里，永不注入孩子的提示词。

唯一索引 `uq_assessments_one_active_per_child`：一个孩子同时只能有一份 active。

`status` 三态（draft / active / archived）只走应用层，不加 CHECK 约束——以后要加「已完成」之类不必再改表。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0022_assessments"
down_revision = "0021_ai_settings"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "assessments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("family_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("child_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("subject", sa.String(20), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("grade_snapshot", sa.String(30), nullable=True),
        sa.Column("stage", sa.String(20), nullable=False),
        sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("items", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("content_md", sa.Text(), nullable=False, server_default=""),
        sa.Column("status", sa.String(12), nullable=False, server_default="draft"),
        sa.Column("created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("model_name", sa.String(120), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["family_id"], ["families.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["child_id"], ["child_profiles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
    )
    op.create_index("ix_assessments_family_id", "assessments", ["family_id"])
    op.create_index("ix_assessments_child_id", "assessments", ["child_id"])
    op.create_index("ix_assessments_child_created", "assessments", ["child_id", "created_at"])
    op.create_index(
        "uq_assessments_one_active_per_child",
        "assessments",
        ["child_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )


def downgrade():
    op.drop_index("uq_assessments_one_active_per_child", table_name="assessments")
    op.drop_index("ix_assessments_child_created", table_name="assessments")
    op.drop_index("ix_assessments_child_id", table_name="assessments")
    op.drop_index("ix_assessments_family_id", table_name="assessments")
    op.drop_table("assessments")
