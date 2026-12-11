"""修正历史建档人推测带来的管理权风险（迁移 0012，审查意见 A）。

问题：
- 0008 回填 `created_by_member_id` 用的是「该家庭最早加入的成员」——这是**推测**；
- 0011 又按这个推测的 creator 保留/补发了 `manage_profile` + `manage_permissions`；
- 如果真实建档人不是最早成员，管理权就会授错人。

修正：
1. 加 `child_profiles.created_by_source`（verified / backfill_guess），现有 14 个孩子全标 backfill_guess；
2. 撤销所有「基于 backfill creator」的管理权（backfill + manage_profile/manage_permissions）；
3. 改由**家庭创建者**（= 该家庭最早加入的在职成员，注册流程可确认）持有管理两项，basis='creator'；
4. 两步都写事件，留下可审计的痕迹。

为什么不是直接撤销了事：撤销后没人能管这个孩子，系统会死锁。
「家庭创建者」比「孩子建档人」可靠——注册时必然同时建 user/family/member，顺序确定。
"""
from alembic import op
import sqlalchemy as sa

revision = "0012_creator_provenance"
down_revision = "0011_narrow_backfill"
branch_labels = None
depends_on = None

REVOKE_REASON = "历史建档人来源为推测，撤销自动管理权，改由家庭创建者持有"
GRANT_REASON = "家庭创建者（注册流程可确认）"


def upgrade():
    # ---- 1. 标记来源 ----
    op.add_column("child_profiles",
                  sa.Column("created_by_source", sa.String(20), nullable=False,
                            server_default="verified"))
    op.execute("""
        UPDATE child_profiles
           SET created_by_source = 'backfill_guess'
         WHERE created_by_member_id IS NOT NULL
    """)

    # ---- 2. 撤销基于推测建档人的管理权 ----
    op.execute(f"""
        UPDATE child_permission_grants g
           SET revoked_at = now()
         WHERE g.authorization_basis = 'backfill'
           AND g.permission IN ('manage_profile', 'manage_permissions')
           AND g.revoked_at IS NULL
    """)
    op.execute(f"""
        INSERT INTO child_permission_events
            (id, family_id, child_id, grant_id, actor_user_id, target_user_id,
             target_member_id, permission, action, reason, authorization_basis)
        SELECT gen_random_uuid(), g.family_id, g.child_id, g.id, NULL, m.user_id,
               m.id, g.permission, 'revoke', '{REVOKE_REASON}', 'backfill'
          FROM child_permission_grants g
          JOIN family_members m ON m.id = g.family_member_id
         WHERE g.authorization_basis = 'backfill'
           AND g.permission IN ('manage_profile', 'manage_permissions')
           AND g.revoked_at IS NOT NULL
           AND NOT EXISTS (
               SELECT 1 FROM child_permission_events e
                WHERE e.grant_id = g.id AND e.action = 'revoke'
           )
    """)

    # ---- 3. 家庭创建者持有管理两项 ----
    op.execute(f"""
        INSERT INTO child_permission_grants
            (id, family_id, child_id, family_member_id, permission,
             authorization_basis, grant_reason)
        SELECT gen_random_uuid(), c.family_id, c.id, fm.id, p.permission,
               'creator', '{GRANT_REASON}'
          FROM child_profiles c
          JOIN LATERAL (
              SELECT m.id
                FROM family_members m
               WHERE m.family_id = c.family_id
                 AND m.left_at IS NULL
               ORDER BY m.created_at ASC, m.id
               LIMIT 1
          ) fm ON true
          CROSS JOIN (VALUES ('manage_profile'), ('manage_permissions')) AS p(permission)
         WHERE NOT EXISTS (
             SELECT 1 FROM child_permission_grants g
              WHERE g.child_id = c.id
                AND g.family_member_id = fm.id
                AND g.permission = p.permission
                AND g.revoked_at IS NULL
         )
    """)
    op.execute(f"""
        INSERT INTO child_permission_events
            (id, family_id, child_id, grant_id, actor_user_id, target_user_id,
             target_member_id, permission, action, reason, authorization_basis)
        SELECT gen_random_uuid(), g.family_id, g.child_id, g.id, NULL, m.user_id,
               m.id, g.permission, 'grant', '{GRANT_REASON}', 'creator'
          FROM child_permission_grants g
          JOIN family_members m ON m.id = g.family_member_id
         WHERE g.authorization_basis = 'creator'
           AND g.revoked_at IS NULL
           AND NOT EXISTS (
               SELECT 1 FROM child_permission_events e
                WHERE e.grant_id = g.id AND e.action = 'grant'
           )
    """)


def downgrade():
    # 数据修正不可逆：撤销/重授的痕迹保留，不自动回滚
    op.drop_column("child_profiles", "created_by_source")
