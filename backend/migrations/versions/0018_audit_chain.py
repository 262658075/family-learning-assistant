"""审计防篡改：哈希链 + 只追加触发器 + 保留策略锚点（迁移 0018）。

做四件事：
1. `access_audit_logs` 加 `seq` / `chain_version` / `prev_hash` / `row_hash`；
2. 新建 `audit_chain_head`（链头，id 恒为 1）和 `audit_retention_anchors`（保留策略锚点）；
3. 回填：给已有的审计行按 (created_at, id) 分配 seq 并算出整条链 —— 回填必须发生在
   创建只追加触发器**之前**，否则 UPDATE 会被自己拦下；
4. PostgreSQL 上加只追加触发器：禁止 UPDATE；禁止 DELETE，除非事务里显式
   `SET LOCAL companion.audit_maintenance = 'on'`（只有保留策略清理会这么干）。

哈希算法直接复用 `app.services.audit_chain.compute_row_hash`，不复制一份：
复制一份迟早会漂，漂了以后旧行就永远验不过。

回滚会丢掉链和触发器 —— 审计行本身保留，但之后不再防篡改。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.services.audit_chain import GENESIS_HASH, compute_row_hash

revision = "0018_audit_chain"
down_revision = "0017_audit_device"
branch_labels = None
depends_on = None


def _is_pg(bind) -> bool:
    return bind.dialect.name == "postgresql"


def upgrade():
    bind = op.get_bind()

    # ---- 1. 新列（先可空，回填后再收紧）----
    op.add_column("access_audit_logs", sa.Column("seq", sa.BigInteger(), nullable=True))
    op.add_column("access_audit_logs",
                  sa.Column("chain_version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("access_audit_logs", sa.Column("prev_hash", sa.String(64), nullable=True))
    op.add_column("access_audit_logs", sa.Column("row_hash", sa.String(64), nullable=True))

    # ---- 2. 链头与保留锚点 ----
    op.create_table(
        "audit_chain_head",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("last_seq", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("last_hash", sa.String(64), nullable=False),
        sa.Column("last_row_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_table(
        "audit_retention_anchors",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("purged_through_seq", sa.BigInteger(), nullable=False),
        sa.Column("purged_through_hash", sa.String(64), nullable=False),
        sa.Column("purged_through_created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rows_deleted", sa.Integer(), nullable=False),
        sa.Column("retention_days", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )

    # ---- 3. 回填链（必须先于触发器）----
    rows = bind.execute(sa.text(
        "SELECT id, family_id, child_id, actor_user_id, action, target_type, target_id,"
        "       authorization_basis, result, client_ip, user_agent, created_at"
        "  FROM access_audit_logs"
        " ORDER BY created_at ASC, id ASC"
    )).fetchall()

    prev_hash = GENESIS_HASH
    last_seq = 0
    last_row_id = None
    for idx, r in enumerate(rows, start=1):
        fields = dict(
            chain_version=1, seq=idx, row_id=r[0],
            family_id=r[1], child_id=r[2], actor_user_id=r[3],
            action=r[4], target_type=r[5], target_id=r[6],
            authorization_basis=r[7], result=r[8],
            client_ip=r[9], user_agent=r[10],
            created_at=r[11], prev_hash=prev_hash,
        )
        row_hash = compute_row_hash(**fields)
        bind.execute(sa.text(
            "UPDATE access_audit_logs"
            "   SET seq = :seq, chain_version = 1, prev_hash = :prev, row_hash = :hash"
            " WHERE id = :id"
        ), {"seq": idx, "prev": prev_hash, "hash": row_hash, "id": r[0]})
        prev_hash = row_hash
        last_seq = idx
        last_row_id = r[0]

    # ---- 4. 收紧 + 链头 ----
    if _is_pg(bind):
        op.alter_column("access_audit_logs", "seq", nullable=False)
    op.create_index("ix_audit_seq", "access_audit_logs", ["seq"], unique=True)
    # 注意：带参数要用 bind.execute，op.execute() 不接受参数（踩过）
    bind.execute(sa.text(
        "INSERT INTO audit_chain_head (id, last_seq, last_hash, last_row_id)"
        " VALUES (1, :seq, :hash, :row_id)"
    ), {"seq": last_seq, "hash": prev_hash, "row_id": last_row_id})

    # ---- 5. 只追加触发器（仅 PostgreSQL；SQLite 测试库走 create_all，没有触发器）----
    # 注意：这里的函数体在 0019 被修正过 —— 末尾的 `RETURN NULL` 会让放行的 DELETE 被静默取消。
    # 已应用的迁移不改，新装机靠 0019 纠正。
    if _is_pg(bind):
        op.execute(sa.text("""
            CREATE OR REPLACE FUNCTION access_audit_logs_append_only() RETURNS trigger AS $$
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    RAISE EXCEPTION 'access_audit_logs 是只追加的（防篡改）：不允许 UPDATE';
                ELSIF TG_OP = 'DELETE' THEN
                    IF current_setting('companion.audit_maintenance', true) IS DISTINCT FROM 'on' THEN
                        RAISE EXCEPTION 'access_audit_logs 是只追加的（防篡改）：不允许 DELETE'
                            '（保留策略清理需先 SET LOCAL companion.audit_maintenance = on）';
                    END IF;
                END IF;
                RETURN NULL;
            END;
            $$ LANGUAGE plpgsql;
        """))
        op.execute(sa.text("""
            CREATE TRIGGER trg_access_audit_logs_append_only
            BEFORE UPDATE OR DELETE ON access_audit_logs
            FOR EACH ROW EXECUTE FUNCTION access_audit_logs_append_only();
        """))


def downgrade():
    bind = op.get_bind()
    if _is_pg(bind):
        op.execute(sa.text(
            "DROP TRIGGER IF EXISTS trg_access_audit_logs_append_only ON access_audit_logs"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS access_audit_logs_append_only()"))
    op.drop_index("ix_audit_seq", table_name="access_audit_logs")
    op.drop_table("audit_retention_anchors")
    op.drop_table("audit_chain_head")
    op.drop_column("access_audit_logs", "row_hash")
    op.drop_column("access_audit_logs", "prev_hash")
    op.drop_column("access_audit_logs", "chain_version")
    op.drop_column("access_audit_logs", "seq")
