"""孩子级授权表（迁移 0006）。

回填口径：升级前「有家庭关系就能按角色访问」，升级后改成「必须有授权」。
为了不让现有家庭立刻瘫掉，把现有每个家庭成员对每个孩子的五项权限都补成正式授权，
依据记为 `backfill`、理由写清楚——它们和以后的授权一样可撤销、可审计。
"""
from alembic import op

revision = "0006_child_permissions"
down_revision = "0005_seq_and_supersede"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE child_permission_grants (
            id UUID PRIMARY KEY,
            family_id UUID NOT NULL REFERENCES families(id) ON DELETE CASCADE,
            child_id UUID NOT NULL REFERENCES child_profiles(id) ON DELETE CASCADE,
            user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            permission VARCHAR(40) NOT NULL,
            granted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            granted_by UUID REFERENCES users(id) ON DELETE SET NULL,
            authorization_basis VARCHAR(40) NOT NULL DEFAULT 'creator',
            grant_reason TEXT,
            revoked_at TIMESTAMPTZ,
            revoked_by UUID REFERENCES users(id) ON DELETE SET NULL,
            CONSTRAINT ck_grant_permission CHECK (
                permission IN ('manage_profile','create_chat','send_message','read_chat','review_memory')
            )
        )
    """)
    op.execute("CREATE INDEX ix_grant_child ON child_permission_grants (child_id)")
    op.execute("CREATE INDEX ix_grant_user ON child_permission_grants (user_id)")
    op.execute("""
        CREATE UNIQUE INDEX uq_active_grant
            ON child_permission_grants (child_id, user_id, permission)
         WHERE revoked_at IS NULL
    """)

    op.execute("""
        CREATE TABLE child_permission_events (
            id UUID PRIMARY KEY,
            family_id UUID NOT NULL,
            child_id UUID NOT NULL,
            grant_id UUID,
            actor_user_id UUID,
            target_user_id UUID NOT NULL,
            permission VARCHAR(40) NOT NULL,
            action VARCHAR(20) NOT NULL,
            occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            reason TEXT,
            authorization_basis VARCHAR(40) NOT NULL DEFAULT 'creator',
            CONSTRAINT ck_event_action CHECK (action IN ('grant','revoke','expire'))
        )
    """)
    op.execute("CREATE INDEX ix_event_child ON child_permission_events (child_id)")

    # 事件表只追加：换掉也能挡住普通账号
    op.execute("""
        CREATE OR REPLACE FUNCTION permission_events_immutable() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION '授权事件只追加，不允许修改或删除';
        END;
        $$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE TRIGGER trg_permission_events_immutable
        BEFORE UPDATE OR DELETE ON child_permission_events
        FOR EACH ROW EXECUTE FUNCTION permission_events_immutable();
    """)

    # ---- 回填：现有成员 × 现有孩子 × 五项 ----
    op.execute("""
        INSERT INTO child_permission_grants
            (id, family_id, child_id, user_id, permission, authorization_basis, grant_reason)
        SELECT gen_random_uuid(), c.family_id, c.id, m.user_id, p.permission,
               'backfill', '迁移回填：升级前按角色放行，升级后补成显式授权'
          FROM child_profiles c
          JOIN family_members m ON m.family_id = c.family_id
         CROSS JOIN (VALUES ('manage_profile'), ('create_chat'), ('send_message'),
                            ('read_chat'), ('review_memory')) AS p(permission)
    """)
    op.execute("""
        INSERT INTO child_permission_events
            (id, family_id, child_id, grant_id, target_user_id, permission, action,
             reason, authorization_basis)
        SELECT gen_random_uuid(), g.family_id, g.child_id, g.id, g.user_id, g.permission,
               'grant', '迁移回填：升级前按角色放行', 'backfill'
          FROM child_permission_grants g
         WHERE g.authorization_basis = 'backfill'
    """)


def downgrade():
    op.execute("DROP TRIGGER IF EXISTS trg_permission_events_immutable ON child_permission_events")
    op.execute("DROP FUNCTION IF EXISTS permission_events_immutable()")
    op.execute("DROP TABLE IF EXISTS child_permission_events")
    op.execute("DROP TABLE IF EXISTS child_permission_grants")
