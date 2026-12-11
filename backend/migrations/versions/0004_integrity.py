"""数据完整性加固：复合约束 + 状态机触发器 + 消息只追加。

背景（外部评审提出）：
- 三个独立外键只能证明「三个对象分别存在」，不能保证它们属于同一家庭/同一孩子；
- status 只校验取值合法，别的写入路径可以直接插 accepted，状态机不是数据库铁律；
- messages 允许 UPDATE，而「原始聊天只追加」是核心原则。

这里把三件事挪进数据库：
1. 被引用表建可引用的复合唯一键，再在 memory_events 上建复合外键；
2. memory_events 插入必须 pending；状态只能 pending → accepted/rejected；内容与来源不可改；
3. messages 禁止 UPDATE（会话/孩子/家庭被删时的级联删除仍允许——那是「整段删除」的产品策略）。
"""
from alembic import op

revision = "0004_integrity"
down_revision = "0003_memory"
branch_labels = None
depends_on = None


def upgrade():
    # ---- 1. 复合唯一键（被引用侧必须先有这个键） ----
    op.create_unique_constraint("uq_child_profiles_id_family", "child_profiles", ["id", "family_id"])
    op.create_unique_constraint("uq_messages_id_child_family", "messages",
                                ["id", "child_id", "family_id"])

    # ---- 2. 复合外键（引用侧） ----
    op.create_foreign_key(
        "fk_memory_child_family", "memory_events", "child_profiles",
        ["child_id", "family_id"], ["id", "family_id"], ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_memory_source_consistent", "memory_events", "messages",
        ["source_message_id", "child_id", "family_id"],
        ["id", "child_id", "family_id"], ondelete="RESTRICT",
    )

    # ---- 3. 记忆状态机触发器 ----
    op.execute("""
        CREATE OR REPLACE FUNCTION memory_events_guard() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'pending' THEN
                    RAISE EXCEPTION '记忆入库一律 pending，不能直接插入 %', NEW.status;
                END IF;
                RETURN NEW;
            END IF;

            IF NEW.status IS DISTINCT FROM OLD.status THEN
                IF OLD.status <> 'pending' OR NEW.status NOT IN ('accepted', 'rejected') THEN
                    RAISE EXCEPTION '状态只能 pending → accepted/rejected（当前 % → %）',
                        OLD.status, NEW.status;
                END IF;
            END IF;

            IF NEW.content IS DISTINCT FROM OLD.content
               OR NEW.source_message_id IS DISTINCT FROM OLD.source_message_id
               OR NEW.source_quote IS DISTINCT FROM OLD.source_quote
               OR NEW.child_id IS DISTINCT FROM OLD.child_id
               OR NEW.family_id IS DISTINCT FROM OLD.family_id THEN
                RAISE EXCEPTION '记忆的内容与来源不可修改，只允许审核改状态';
            END IF;

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE TRIGGER trg_memory_events_guard
        BEFORE INSERT OR UPDATE ON memory_events
        FOR EACH ROW EXECUTE FUNCTION memory_events_guard();
    """)

    # ---- 4. 聊天消息只追加 ----
    op.execute("""
        CREATE OR REPLACE FUNCTION messages_immutable() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION '聊天消息只追加，不允许修改（id=%）', OLD.id;
        END;
        $$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE TRIGGER trg_messages_immutable
        BEFORE UPDATE ON messages
        FOR EACH ROW EXECUTE FUNCTION messages_immutable();
    """)


def downgrade():
    op.execute("DROP TRIGGER IF EXISTS trg_messages_immutable ON messages")
    op.execute("DROP FUNCTION IF EXISTS messages_immutable()")
    op.execute("DROP TRIGGER IF EXISTS trg_memory_events_guard ON memory_events")
    op.execute("DROP FUNCTION IF EXISTS memory_events_guard()")
    op.drop_constraint("fk_memory_source_consistent", "memory_events", type_="foreignkey")
    op.drop_constraint("fk_memory_child_family", "memory_events", type_="foreignkey")
    op.drop_constraint("uq_messages_id_child_family", "messages", type_="unique")
    op.drop_constraint("uq_child_profiles_id_family", "child_profiles", type_="unique")
