"""修正只追加触发器：放行 DELETE 时必须 `RETURN OLD`（迁移 0019）。

0018 建的触发器函数最后一行是 `RETURN NULL`。PostgreSQL 的 **BEFORE ROW** 触发器返回 NULL 时，
这一行的操作会被**静默取消** —— 不报错，也不删行。于是保留策略清理（purge）在打开开关之后
一行都删不掉，却照样写下「已删 N 行」的锚点；下一次 `verify_chain` 会报
「seq N 早于保留锚点，本该被清理却还在」，看上去像有人往链里插了假记录。

是**真 PostgreSQL 测试套件**抓到的：SQLite 测试库走 `Base.metadata.create_all`，没有触发器，
本地全绿也测不出来。线上库当时还没跑过 purge，没有造成实际损害。

修正：DELETE 放行时 `RETURN OLD`（BEFORE DELETE 要返回 OLD 才会真的删掉这一行）；
UPDATE 一律拦下，所以正常路径走不到 `RETURN NEW`。

不改 0018：它已经在真库上应用过了，改已应用的迁移等于让「同一份代码在不同机器上跑出不同历史」。
新装机的机器会依次跑 0018 → 0019，结果一致。
"""
from alembic import op
import sqlalchemy as sa

revision = "0019_audit_trigger_return_old"
down_revision = "0018_audit_chain"
branch_labels = None
depends_on = None

_FIXED = """
    CREATE OR REPLACE FUNCTION access_audit_logs_append_only() RETURNS trigger AS $$
    BEGIN
        IF TG_OP = 'UPDATE' THEN
            RAISE EXCEPTION 'access_audit_logs 是只追加的（防篡改）：不允许 UPDATE';
        ELSIF TG_OP = 'DELETE' THEN
            IF current_setting('companion.audit_maintenance', true) IS DISTINCT FROM 'on' THEN
                RAISE EXCEPTION 'access_audit_logs 是只追加的（防篡改）：不允许 DELETE'
                    '（保留策略清理需先 SET LOCAL companion.audit_maintenance = on）';
            END IF;
            RETURN OLD;   -- BEFORE DELETE 必须返回 OLD 才会真的删掉这一行（返回 NULL 会静默取消）
        END IF;
        RETURN NEW;       -- UPDATE 已被上面拦下，正常路径到不了这里
    END;
    $$ LANGUAGE plpgsql;
"""

_BROKEN_0018 = """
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
"""


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return          # SQLite 没有触发器（测试库走 create_all）
    op.execute(sa.text(_FIXED))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    # 回滚就老实回到 0018 的样子（包括它那个 bug），不假装没发生过
    op.execute(sa.text(_BROKEN_0018))
