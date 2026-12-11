"""身份档案列（迁移 0025）。

背景
----
2026-12-09 主人拍板：记忆是整个 Project Companion 的底座，不属于任何一个模型。
第一阶段只做 **P0 身份档案**：让助手知道自己叫什么、正在陪谁说话，并且语音与文字
两条路都注入同一份身份信息。其余（会话摘要 / 长期记忆升级规则 / 事件检索）本批不动。

改动（两张表各加一列，不重建、不动既有数据）
------------------------------------------
1. `families.assistant_name`：这个家里的助理叫什么。默认「小汐」，家长或孩子可以改
   （孩子把助理叫成「豆包」这类，必须在下一轮就生效，不能靠模型自己记）。
2. `child_profiles.nickname`：孩子希望被怎么叫。空着就用 `display_name`。

两列都有明确默认/可空，升级时既有行不需要回填任何业务数据。
"""
from alembic import op
import sqlalchemy as sa

revision = "0025_identity_names"
down_revision = "0024_memory_exam_source"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("families", sa.Column(
        "assistant_name", sa.String(length=40), nullable=False, server_default="小汐"))
    op.add_column("child_profiles", sa.Column(
        "nickname", sa.String(length=40), nullable=True))


def downgrade():
    op.drop_column("child_profiles", "nickname")
    op.drop_column("families", "assistant_name")
