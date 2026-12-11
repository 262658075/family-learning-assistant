"""审计行不再随业务实体消失或被改写（迁移 0020）。

背景
----
`access_audit_logs` 原来是这么建外键的：

| 列 | 原来 | 后果 |
|---|---|---|
| `family_id` | `REFERENCES families(id) ON DELETE CASCADE` | 删家庭 → 审计行被**删掉** → 从链中间删行 = 断链 |
| `child_id` | `REFERENCES child_profiles(id) ON DELETE CASCADE` | 删孩子档案 → 同上 |
| `actor_user_id` | `REFERENCES users(id) ON DELETE SET NULL` | 删账号 → 审计行被**改写** → `row_hash` 覆盖该列 = 断链 |

也就是说：现在只要删掉任何一个有审计记录的家庭/孩子/账号，这条防篡改链就永久坏掉，
`verify_chain` 会一直报「审计被改过」。今天还没有删除功能所以没炸，但「儿童数据导出/删除」
是明摆着的硬缺口 —— 地基必须先打对。

改法
----
**去掉这三个外键**（列本身不动：`family_id`/`child_id` 仍 NOT NULL，`actor_user_id` 仍可空）。
审计行原地保留、字段一个都不改，指向的实体没了就让它悬空 —— 这正是「历史证据」该有的样子。

为什么不是改成 `ON DELETE NO ACTION`：那会让「删掉任何有审计记录的孩子」直接失败，
等于把删除功能堵死；而且审计表本来就不该反过来约束业务表的生命周期。

回滚
----
重新加回外键，但用 `NOT VALID`：历史行里已经有悬空引用时 `ADD CONSTRAINT` 会直接失败，
`NOT VALID` 让「已有的悬空行」被容忍、之后新写入仍受约束。回滚后删除功能要重新评估。
"""
from alembic import op
import sqlalchemy as sa

revision = "0020_audit_no_fk"
down_revision = "0019_audit_trigger_return_old"
branch_labels = None
depends_on = None

_FKS = (
    ("access_audit_logs_family_id_fkey", "family_id", "families", "CASCADE", False),
    ("access_audit_logs_child_id_fkey", "child_id", "child_profiles", "CASCADE", False),
    ("access_audit_logs_actor_user_id_fkey", "actor_user_id", "users", "SET NULL", True),
)


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return          # SQLite 测试库走 create_all，模型里已经没有外键了
    # 不写死约束名：不同迁移路径建出来的名字可能不同，直接问库里现在有哪些外键
    rows = bind.execute(sa.text(
        "SELECT conname FROM pg_constraint"
        " WHERE conrelid = 'access_audit_logs'::regclass AND contype = 'f'"
    )).fetchall()
    for (name,) in rows:
        op.drop_constraint(name, "access_audit_logs", type_="foreignkey")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for name, col, ref, action, _nullable in _FKS:
        op.execute(sa.text(
            f"ALTER TABLE access_audit_logs ADD CONSTRAINT {name} "
            f"FOREIGN KEY ({col}) REFERENCES {ref}(id) ON DELETE {action} NOT VALID"
        ))
