"""收窄 0006 的 backfill 授权（迁移 0011，CHILD-ACCESS-DESIGN v2.0）。

0006 把「每个成员 × 每个孩子 × 五项」全补成了授权，等于把「建档」变成了
「能读孩子全部私聊」。v2.0 的口径：
- 建档人只保留 manage_profile，并补一条 manage_permissions；
- 其余 backfill 授权一律撤销（留 revoke 事件，可审计）。

注意：这是有意的收窄。撤销后演示协作者会失去现有可见性，需要重新授权。
"""
from alembic import op

revision = "0011_narrow_backfill"
down_revision = "0010_child_accounts"
branch_labels = None
depends_on = None

REASON = "v2 收窄：建档人不再默认持有聊天/审核权"


def upgrade():
    # ---- 1. 撤销：除「建档人的 manage_profile」外，backfill 授权全部作废 ----
    op.execute(f"""
        UPDATE child_permission_grants g
           SET revoked_at = now()
          FROM child_profiles c
         WHERE g.child_id = c.id
           AND g.authorization_basis = 'backfill'
           AND g.revoked_at IS NULL
           AND NOT (g.permission = 'manage_profile'
                    AND g.family_member_id = c.created_by_member_id)
    """)

    # ---- 2. 给建档人补 manage_permissions（原来五项里没有这一项） ----
    op.execute("""
        INSERT INTO child_permission_grants
            (id, family_id, child_id, family_member_id, permission,
             authorization_basis, grant_reason)
        SELECT gen_random_uuid(), c.family_id, c.id, c.created_by_member_id,
               'manage_permissions', 'backfill', 'v2 收窄：建档人补授权管理权'
          FROM child_profiles c
         WHERE c.created_by_member_id IS NOT NULL
           AND NOT EXISTS (
               SELECT 1 FROM child_permission_grants g
                WHERE g.child_id = c.id
                  AND g.family_member_id = c.created_by_member_id
                  AND g.permission = 'manage_permissions'
                  AND g.revoked_at IS NULL
           )
    """)

    # ---- 3. 事件：被撤销的写 revoke ----
    op.execute(f"""
        INSERT INTO child_permission_events
            (id, family_id, child_id, grant_id, actor_user_id, target_user_id,
             target_member_id, permission, action, reason, authorization_basis)
        SELECT gen_random_uuid(), g.family_id, g.child_id, g.id, NULL, m.user_id,
               m.id, g.permission, 'revoke', '{REASON}', 'backfill'
          FROM child_permission_grants g
          JOIN family_members m ON m.id = g.family_member_id
         WHERE g.authorization_basis = 'backfill'
           AND g.revoked_at IS NOT NULL
           AND NOT EXISTS (
               SELECT 1 FROM child_permission_events e
                WHERE e.grant_id = g.id AND e.action = 'revoke'
           )
    """)

    # ---- 4. 事件：补的 manage_permissions 写 grant ----
    op.execute("""
        INSERT INTO child_permission_events
            (id, family_id, child_id, grant_id, actor_user_id, target_user_id,
             target_member_id, permission, action, reason, authorization_basis)
        SELECT gen_random_uuid(), g.family_id, g.child_id, g.id, NULL, m.user_id,
               m.id, g.permission, 'grant', 'v2 收窄：建档人补授权管理权', 'backfill'
          FROM child_permission_grants g
          JOIN family_members m ON m.id = g.family_member_id
         WHERE g.authorization_basis = 'backfill'
           AND g.permission = 'manage_permissions'
           AND g.revoked_at IS NULL
           AND NOT EXISTS (
               SELECT 1 FROM child_permission_events e
                WHERE e.grant_id = g.id AND e.action = 'grant'
           )
    """)


def downgrade():
    """数据收窄不可逆：撤销掉的授权不会因为降级而恢复。
    保留空实现并在项目文档里写明——这是有意的，不假装能回滚数据。
    """
    pass
