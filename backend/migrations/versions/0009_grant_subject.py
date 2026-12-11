"""授权主体改 family_member_id（迁移 0009，CHILD-ACCESS-DESIGN v2.0）。

背景：授权原来绑 user_id，成员退出再加入后旧授权会复活。
改成绑 family_member_id：成员退出（left_at 非空）即失效，重新加入是新成员行。

回填：
- 按 (family_id, user_id) join 在职成员；
- 找不到在职成员的旧授权 → 标 revoked（它们本来就不该再生效）；
- 事件表补 target_member_id（按 grant_id 回填）。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0009_grant_subject"
down_revision = "0008_member_lifecycle"
branch_labels = None
depends_on = None


def upgrade():
    # ---- 1. 加列并回填 ----
    op.add_column("child_permission_grants",
                  sa.Column("family_member_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.execute("""
        UPDATE child_permission_grants g
           SET family_member_id = m.id
          FROM family_members m
         WHERE m.family_id = g.family_id
           AND m.user_id = g.user_id
           AND m.left_at IS NULL
    """)
    # 找不到在职成员的旧授权：作废（保留行便于审计，但不再生效）
    op.execute("""
        UPDATE child_permission_grants
           SET revoked_at = now()
         WHERE family_member_id IS NULL
           AND revoked_at IS NULL
    """)
    # 兜底：如果仍有 NULL（不应发生），直接报错而不是让迁移静默通过
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM child_permission_grants WHERE family_member_id IS NULL) THEN
                RAISE EXCEPTION '有授权无法回填到在职成员，请人工核对 child_permission_grants';
            END IF;
        END $$;
    """)

    # ---- 2. 约束与索引 ----
    # 权限清单从五项扩到六项（新增 manage_permissions），约束要同步
    op.drop_constraint("ck_grant_permission", "child_permission_grants", type_="check")
    op.create_check_constraint(
        "ck_grant_permission", "child_permission_grants",
        "permission IN ('manage_profile','manage_permissions','create_chat',"
        "'send_message','read_chat','review_memory')",
    )
    op.execute("DROP INDEX IF EXISTS uq_active_grant")
    op.execute("DROP INDEX IF EXISTS ix_grant_user")
    op.create_index("ix_grant_member", "child_permission_grants", ["family_member_id"])
    op.execute("""
        CREATE UNIQUE INDEX uq_active_grant
            ON child_permission_grants (child_id, family_member_id, permission)
         WHERE revoked_at IS NULL
    """)
    op.alter_column("child_permission_grants", "family_member_id", nullable=False)
    op.create_foreign_key(
        "fk_grant_family_member", "child_permission_grants", "family_members",
        ["family_member_id"], ["id"], ondelete="CASCADE",
    )

    # ---- 3. 删旧列 ----
    op.drop_column("child_permission_grants", "user_id")

    # ---- 4. 事件表补 target_member_id ----
    # 这是受控维护：事件表平时禁止 UPDATE（0006 的 trg_permission_events_immutable），
    # 回填属于迁移维护，临时关闭、回填完立刻恢复（与 0005 处理 messages 同一手法）。
    op.add_column("child_permission_events",
                  sa.Column("target_member_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.execute("ALTER TABLE child_permission_events DISABLE TRIGGER trg_permission_events_immutable")
    op.execute("""
        UPDATE child_permission_events e
           SET target_member_id = g.family_member_id
          FROM child_permission_grants g
         WHERE e.grant_id = g.id
           AND e.target_member_id IS NULL
    """)
    op.execute("ALTER TABLE child_permission_events ENABLE TRIGGER trg_permission_events_immutable")


def downgrade():
    # 降级回五项权限：先清掉六项里多出来的 manage_permissions（降级本身是破坏性的）
    op.execute("DELETE FROM child_permission_grants WHERE permission = 'manage_permissions'")
    op.drop_constraint("ck_grant_permission", "child_permission_grants", type_="check")
    op.create_check_constraint(
        "ck_grant_permission", "child_permission_grants",
        "permission IN ('manage_profile','create_chat','send_message','read_chat','review_memory')",
    )
    op.add_column("child_permission_grants",
                  sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.execute("""
        UPDATE child_permission_grants g
           SET user_id = m.user_id
          FROM family_members m
         WHERE m.id = g.family_member_id
    """)
    op.alter_column("child_permission_grants", "user_id", nullable=False)
    op.drop_constraint("fk_grant_family_member", "child_permission_grants", type_="foreignkey")
    op.execute("DROP INDEX IF EXISTS uq_active_grant")
    op.execute("DROP INDEX IF EXISTS ix_grant_member")
    op.create_index("ix_grant_user", "child_permission_grants", ["user_id"])
    op.execute("""
        CREATE UNIQUE INDEX uq_active_grant
            ON child_permission_grants (child_id, user_id, permission)
         WHERE revoked_at IS NULL
    """)
    op.drop_column("child_permission_grants", "family_member_id")
    op.drop_column("child_permission_events", "target_member_id")
