"""会话内顺序 seq + 状态机放行 accepted→superseded。

为什么加 seq（外部评审）：
- created_at 是时间信息，不是会话内的业务顺序；两个请求可能落同一时间戳，
  现在靠「回复 +1 微秒」只是补丁。
- 加 seq 后：时间戳回答「什么时候」，seq 回答「会话里的先后」。

为什么放宽状态机：
- v1.4 的触发器只允许 pending→accepted/rejected，会挡住将来「人工确认的纠正」。
- v1.3 已定：superseded 只能由「纠正」触发，且必须人工确认。
"""
from alembic import op
import sqlalchemy as sa

revision = "0005_seq_and_supersede"
down_revision = "0004_integrity"
branch_labels = None
depends_on = None


def upgrade():
    # ---- 1. messages.seq ----
    op.add_column("messages", sa.Column("seq", sa.BigInteger(), nullable=True))
    # 回填需要改历史行，而 v1.4 的「消息只追加」触发器会拦住它——
    # 这正是受控维护场景：迁移里临时关闭，回填完立刻恢复。
    op.execute("ALTER TABLE messages DISABLE TRIGGER trg_messages_immutable")
    op.execute("""
        WITH numbered AS (
            SELECT id, row_number() OVER (
                PARTITION BY conversation_id ORDER BY created_at, id
            ) AS rn
            FROM messages
        )
        UPDATE messages m SET seq = n.rn FROM numbered n WHERE m.id = n.id;
    """)
    op.execute("ALTER TABLE messages ENABLE TRIGGER trg_messages_immutable")
    op.alter_column("messages", "seq", nullable=False)
    op.create_unique_constraint("uq_messages_conversation_seq", "messages",
                                ["conversation_id", "seq"])

    # ---- 2. 状态机放行 accepted → superseded ----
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
                IF OLD.status = 'pending' AND NEW.status IN ('accepted', 'rejected') THEN
                    NULL;                                  -- 正常审核
                ELSIF OLD.status = 'accepted' AND NEW.status = 'superseded' THEN
                    IF NEW.superseded_by IS NULL THEN
                        RAISE EXCEPTION '标 superseded 时必须给出被哪条新记忆取代';
                    END IF;
                ELSE
                    RAISE EXCEPTION '不允许的状态转换 % → %', OLD.status, NEW.status;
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


def downgrade():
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
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
    """)
    op.drop_constraint("uq_messages_conversation_seq", "messages", type_="unique")
    op.drop_column("messages", "seq")
