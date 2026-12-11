"""摸底考核：作答、阅卷、诊断、冷却（迁移 0023）。

新增：
- `assessments` 加四列：`textbook`（教材版本）、`scope`（知识范围/章节）、
  `target`（考核目标：formal / practice / retest）、`selfcheck`（出题自检结果）；
- `assessment_attempts`：一次作答（断点续答靠它，状态 in_progress / submitted / graded / abandoned）；
- `attempt_answers`：每题作答与判定（verdict 五态，含 uncertain；uncertain 可由家长人工确认）；
- `knowledge_states`：知识点当前状态（(child_id, subject, point) 唯一）；
- `knowledge_events`：知识点变化轨迹（只追加，不覆盖）；
- `assessment_settings`：家庭级冷却天数（默认 30 天，家长可调）。

为什么不把 verdict 写成 CHECK 约束
--------------------------------
`verdict` 以后大概率还会加值（比如「缺考」「判题超时」），约束一加就要再来一次迁移；
类型和长度已经能防住脏数据，语义交给应用层。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0023_assessment_attempts"
down_revision = "0022_assessments"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("assessments", sa.Column("textbook", sa.String(60), nullable=True))
    op.add_column("assessments", sa.Column("scope", sa.String(200), nullable=True))
    op.add_column("assessments", sa.Column("target", sa.String(12), nullable=False, server_default="formal"))
    op.add_column("assessments", sa.Column("selfcheck", postgresql.JSONB(), nullable=False,
                                           server_default=sa.text("'{}'::jsonb")))

    op.create_table(
        "assessment_attempts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("family_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("child_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("assessment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="in_progress"),
        sa.Column("kind", sa.String(12), nullable=False, server_default="formal"),
        sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("answered_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("force_reason", sa.String(200), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("graded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("model_name", sa.String(120), nullable=True),
        sa.Column("report", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.ForeignKeyConstraint(["family_id"], ["families.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["child_id"], ["child_profiles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["assessment_id"], ["assessments.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_assessment_attempts_family_id", "assessment_attempts", ["family_id"])
    op.create_index("ix_assessment_attempts_child_id", "assessment_attempts", ["child_id"])
    op.create_index("ix_attempts_child_started", "assessment_attempts", ["child_id", "started_at"])
    op.create_index("ix_attempts_assessment", "assessment_attempts", ["assessment_id"])

    op.create_table(
        "attempt_answers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("attempt_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("item_no", sa.Integer(), nullable=False),
        sa.Column("answer_kind", sa.String(10), nullable=False, server_default="text"),
        sa.Column("answer_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("verdict", sa.String(12), nullable=False, server_default="pending"),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("error_type", sa.String(20), nullable=True),
        sa.Column("graded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("reviewed_verdict", sa.String(12), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_note", sa.String(200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["attempt_id"], ["assessment_attempts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["reviewed_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("attempt_id", "item_no", name="uq_attempt_answers_item"),
    )
    op.create_index("ix_attempt_answers_attempt_id", "attempt_answers", ["attempt_id"])

    op.create_table(
        "knowledge_states",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("child_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("subject", sa.String(20), nullable=False),
        sa.Column("point", sa.String(80), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="unknown"),
        sa.Column("error_type", sa.String(20), nullable=True),
        sa.Column("evidence_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["child_id"], ["child_profiles.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("child_id", "subject", "point", name="uq_knowledge_state"),
    )
    op.create_index("ix_knowledge_states_child_id", "knowledge_states", ["child_id"])

    op.create_table(
        "knowledge_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("child_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("subject", sa.String(20), nullable=False),
        sa.Column("point", sa.String(80), nullable=False),
        sa.Column("attempt_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("assessment_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("verdict", sa.String(12), nullable=False, server_default="uncertain"),
        sa.Column("error_type", sa.String(20), nullable=True),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["child_id"], ["child_profiles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["attempt_id"], ["assessment_attempts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["assessment_id"], ["assessments.id"], ondelete="SET NULL"),
    )
    op.create_index("ix_knowledge_events_child_id", "knowledge_events", ["child_id"])
    op.create_index("ix_knowledge_events_child_created", "knowledge_events", ["child_id", "created_at"])

    op.create_table(
        "assessment_settings",
        sa.Column("family_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("cooldown_days", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["family_id"], ["families.id"], ondelete="CASCADE"),
    )


def downgrade():
    op.drop_table("assessment_settings")

    op.drop_index("ix_knowledge_events_child_created", table_name="knowledge_events")
    op.drop_index("ix_knowledge_events_child_id", table_name="knowledge_events")
    op.drop_table("knowledge_events")

    op.drop_index("ix_knowledge_states_child_id", table_name="knowledge_states")
    op.drop_table("knowledge_states")

    op.drop_index("ix_attempt_answers_attempt_id", table_name="attempt_answers")
    op.drop_table("attempt_answers")

    op.drop_index("ix_attempts_assessment", table_name="assessment_attempts")
    op.drop_index("ix_attempts_child_started", table_name="assessment_attempts")
    op.drop_index("ix_assessment_attempts_child_id", table_name="assessment_attempts")
    op.drop_index("ix_assessment_attempts_family_id", table_name="assessment_attempts")
    op.drop_table("assessment_attempts")

    op.drop_column("assessments", "selfcheck")
    op.drop_column("assessments", "target")
    op.drop_column("assessments", "scope")
    op.drop_column("assessments", "textbook")
