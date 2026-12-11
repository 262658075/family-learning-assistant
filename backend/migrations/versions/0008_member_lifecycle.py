"""成员生命周期 + 建档人（迁移 0008，CHILD-ACCESS-DESIGN v2.0）。

1. family_members.left_at：退出不删行，保留退出史；
   唯一约束从 (family_id, user_id) 改为「仅在职成员唯一」的部分唯一索引。
2. child_profiles.created_by_member_id：记录建档人，作为收窄 0006 回填的依据。

回填口径：历史孩子没有「谁建的」记录，用「该家庭最早加入的成员」近似，标注在注释里。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0008_member_lifecycle"
down_revision = "0007_evidence_chain"
branch_labels = None
depends_on = None


def upgrade():
    # ---- 1. 成员生命周期 ----
    op.add_column("family_members", sa.Column("left_at", sa.DateTime(timezone=True), nullable=True))
    op.drop_constraint("uq_family_user", "family_members", type_="unique")
    op.execute("""
        CREATE UNIQUE INDEX uq_family_user_active
            ON family_members (family_id, user_id)
         WHERE left_at IS NULL
    """)

    # ---- 2. 建档人 ----
    op.add_column("child_profiles",
                  sa.Column("created_by_member_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_child_created_by_member", "child_profiles", "family_members",
        ["created_by_member_id"], ["id"], ondelete="SET NULL",
    )
    # 历史近似：取该家庭最早加入的成员。没有准确来源，只为让收窄有依据。
    op.execute("""
        UPDATE child_profiles c
           SET created_by_member_id = (
               SELECT m.id
                 FROM family_members m
                WHERE m.family_id = c.family_id
                ORDER BY m.created_at ASC, m.id
                LIMIT 1
           )
         WHERE c.created_by_member_id IS NULL
    """)


def downgrade():
    op.drop_constraint("fk_child_created_by_member", "child_profiles", type_="foreignkey")
    op.drop_column("child_profiles", "created_by_member_id")
    op.execute("DROP INDEX IF EXISTS uq_family_user_active")
    op.create_unique_constraint("uq_family_user", "family_members", ["family_id", "user_id"])
    op.drop_column("family_members", "left_at")
