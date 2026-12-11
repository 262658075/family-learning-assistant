"""迁移 0026/0027 的真实 PostgreSQL 回归。

SQLite 用 `Base.metadata.create_all`，不会走 Alembic，所以这条只在
`TEST_DATABASE_URL` 指向真实 PG 时运行。它守两件事：

1. Alembic 真的到了 head；
2. JSONB 的 server default 不是被多包一层引号的字符串（`'''[]'''`），
   而是 PostgreSQL 认可的 `'[]'::jsonb` / `'{}'::jsonb`。

第 2 条是 2026-12-10 在 PG 上实际踩到的迁移 bug：SQLite 测不出来，
因为 SQLite 根本不执行这段 DDL。
"""
import os

import pytest
from sqlalchemy import text

PG_ONLY = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="需要 TEST_DATABASE_URL 指向真实 PostgreSQL",
)

JSONB_COLUMNS = {
    "conversation_teaching_states.queue",
    "ai_traces.params",
    "ai_traces.history",
    "ai_traces.blocks",
    "ai_traces.decision",
    "ai_traces.usage",
    "ai_traces.validation",
}


@PG_ONLY
def test_alembic_head_and_jsonb_defaults(engine):
    with engine.connect() as conn:
        head = conn.execute(
            text("select version_num from alembic_version")
        ).scalar_one()
        rows = conn.execute(text("""
            select table_name || '.' || column_name as column_name,
                   column_default
            from information_schema.columns
            where table_schema = 'public'
              and table_name in ('conversation_teaching_states', 'ai_traces')
              and data_type = 'jsonb'
        """)).all()

    assert head == "0027_ai_traces"
    defaults = dict(rows)
    assert set(defaults) == JSONB_COLUMNS
    for column in JSONB_COLUMNS:
        assert defaults[column] is not None, column
        assert defaults[column].endswith("::jsonb"), (column, defaults[column])
