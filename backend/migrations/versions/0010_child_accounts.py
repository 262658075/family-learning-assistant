"""孩子登录账号（迁移 0010，CHILD-ACCESS-DESIGN v2.0）。

- child_profiles.user_id：孩子自己的账号（1:1，可空；现有孩子不回填）；
- family_members.role 允许 'child'。

孩子账号的权限在应用层创建时授予（create_chat / send_message / read_chat），
不给孩子 manage_profile / manage_permissions / review_memory。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0010_child_accounts"
down_revision = "0009_grant_subject"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("child_profiles",
                  sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_child_user", "child_profiles", "users",
        ["user_id"], ["id"], ondelete="SET NULL",
    )
    op.create_unique_constraint("uq_child_profiles_user", "child_profiles", ["user_id"])

    op.drop_constraint("ck_family_members_role", "family_members", type_="check")
    op.create_check_constraint(
        "ck_family_members_role", "family_members",
        "role IN ('parent', 'guardian', 'collaborator', 'child')",
    )


def downgrade():
    op.drop_constraint("ck_family_members_role", "family_members", type_="check")
    op.create_check_constraint(
        "ck_family_members_role", "family_members",
        "role IN ('parent', 'guardian', 'collaborator')",
    )
    op.drop_constraint("uq_child_profiles_user", "child_profiles", type_="unique")
    op.drop_constraint("fk_child_user", "child_profiles", type_="foreignkey")
    op.drop_column("child_profiles", "user_id")
