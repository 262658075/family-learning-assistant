"""证据链三字段：provenance_type / confidence 可空 / corrected_from。

背景（BATCH6 评审）：
- 人工纠正产生的记忆沿用旧原文当证据，且写死 confidence=1.0——那不是任何模型的输出，
  是在伪造「模型置信度」这个信号；
- 只有旧记忆上的 superseded_by 反向指，顺着新记忆查不到「它是怎么来的」。

改动（对应 docs/MEMORY-DESIGN.md v1.5）：
1. provenance_type：model（模型提炼）/ manual（人工纠正）；
2. 人工行的 confidence 置 NULL；
3. corrected_from：新记忆正向指向被纠正的旧记忆，形成
   新记忆 → corrected_from → 旧记忆 → source_message_id → 原文 的完整链条。

回填口径：
- proposed_by='manual/correct' 的行 → manual，confidence 置 NULL；
- 其余行 → model；
- 被 superseded_by 指向的那条新记忆 → corrected_from 指回旧记忆。

顺序很重要：先回填，再加 CHECK、再替换触发器。
（触发器禁止改 corrected_from，回填必须在收紧之前完成。）
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0007_evidence_chain"
down_revision = "0006_child_permissions"
branch_labels = None
depends_on = None


def upgrade():
    # ---- 1. 加列 ----
    op.add_column(
        "memory_events",
        sa.Column("provenance_type", sa.String(20), nullable=False,
                  server_default="model"),
    )
    op.add_column(
        "memory_events",
        sa.Column("corrected_from", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_memory_corrected_from", "memory_events", "memory_events",
        ["corrected_from"], ["id"], ondelete="SET NULL",
    )

    # ---- 2. 回填（先于约束与触发器收紧） ----
    # 2.1 人工纠正的行：标 manual、清掉伪造的 1.0 置信度
    op.execute("""
        UPDATE memory_events
           SET provenance_type = 'manual',
               confidence = NULL
         WHERE proposed_by = 'manual/correct';
    """)
    # 2.2 旧记忆 superseded_by 指向的新记忆：补上正向 corrected_from
    op.execute("""
        UPDATE memory_events AS fresh
           SET corrected_from = old.id
          FROM memory_events AS old
         WHERE old.status = 'superseded'
           AND old.superseded_by = fresh.id
           AND fresh.provenance_type = 'manual'
           AND fresh.corrected_from IS NULL;
    """)

    # ---- 3. 约束 ----
    op.create_check_constraint(
        "ck_memory_provenance", "memory_events",
        "provenance_type IN ('model', 'manual')",
    )
    op.create_check_constraint(
        "ck_memory_manual_confidence", "memory_events",
        "provenance_type <> 'manual' OR confidence IS NULL",
    )
    op.create_check_constraint(
        "ck_memory_manual_corrected_from", "memory_events",
        "provenance_type <> 'manual' OR corrected_from IS NOT NULL",
    )

    # ---- 4. 触发器收紧：来源类型与纠正链条一经插入不可改 ----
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

            IF NEW.provenance_type IS DISTINCT FROM OLD.provenance_type
               OR NEW.corrected_from IS DISTINCT FROM OLD.corrected_from THEN
                RAISE EXCEPTION '记忆的来源类型与纠正链条不可修改';
            END IF;

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
    """)


def downgrade():
    # 恢复 0005 版触发器（不含证据链字段校验）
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
                    NULL;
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
    op.drop_constraint("ck_memory_manual_corrected_from", "memory_events", type_="check")
    op.drop_constraint("ck_memory_manual_confidence", "memory_events", type_="check")
    op.drop_constraint("ck_memory_provenance", "memory_events", type_="check")
    op.drop_constraint("fk_memory_corrected_from", "memory_events", type_="foreignkey")
    op.drop_column("memory_events", "corrected_from")
    op.drop_column("memory_events", "provenance_type")
