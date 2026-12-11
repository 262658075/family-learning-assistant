"""清理历史测试家庭（保留指定家庭），历史证据表一行都不动。

    docker compose exec -T api python -m app.cli.family_cleanup --keep <family_id> --dry-run
    docker compose exec -T api python -m app.cli.family_cleanup --keep <family_id> --yes

为什么需要
----------
装机/开发机上常留着联调、评测留下的家庭（这台机器上有 28 个）。留着不影响功能，但会让
「单家庭」假设失效 —— 后台密码设置就曾因此被卡住（batch 36）。清理需要一个**显式、
失败回滚、不动历史证据**的入口，而不是随手 `DELETE`。

三条硬规矩
----------
1. **历史证据表一行都不删、一个字段都不改**：`access_audit_logs`（哈希链，迁移 0020 去掉外键）
   和 `child_permission_events`（`trg_permission_events_immutable`，连开关都没有，DELETE 直接被拒）。
   它们没有外键，删家庭不会连带删它们；留下的行会指向已删的家庭/孩子/账号 —— 悬空引用是允许的，
   这正是「历史证据」该有的样子。
2. **先验链、删完再验链，不自洽就整体回滚。** 清理前链必须是好的（否则分不清是不是自己弄坏的）；
   删完在同一事务里再验一次，不通过就 rollback，库里什么都不变。
3. **不许删设了后台密码的那个家庭**（它就是正在用的那个）；不许一个 `--keep` 都不给（那等于清库）。

删除顺序有讲究：`memory_events.source_message_id` 对 `messages` 是 RESTRICT，
所以必须先删记忆、再删消息；不能指望级联的先后顺序。

`run()` 是纯逻辑（吃一个 Session，不 commit），`main()` 负责参数、会话、commit/rollback 和退出码。
"""
import argparse
import json
import sys
import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models.access_audit import AccessAuditLog
from app.models.child import ChildProfile
from app.models.child_permission import ChildPermissionEvent, ChildPermissionGrant
from app.models.conversation import Conversation, Message
from app.models.family import Family, FamilyInvite, FamilyMember
from app.models.memory import MemoryEvent
from app.models.user import User
from app.services import audit_chain

# (表名, 模型, 按哪一列筛) —— 顺序即删除顺序
_DELETE_ORDER = (
    ("memory_events", MemoryEvent, "family_id"),      # 必须先于 messages（source_message_id 是 RESTRICT）
    ("child_permission_grants", ChildPermissionGrant, "family_id"),
    ("messages", Message, "family_id"),
    ("conversations", Conversation, "family_id"),
    ("family_invites", FamilyInvite, "family_id"),
    ("child_profiles", ChildProfile, "family_id"),
    ("family_members", FamilyMember, "family_id"),
)

# 历史证据表：清理**一行都不碰**（踩过：真删时 `child_permission_events` 的
# `trg_permission_events_immutable` 连开关都没有，DELETE 直接被拒 —— 好在整体回滚了）。
# 两张表都没有外键（授权事件本来就没有；审计表的外键在迁移 0020 去掉），
# 所以留着它们不影响删家庭，只是它们的 family_id/child_id/user_id 会指向已删实体 —— 悬空引用是允许的。
_HISTORY_TABLES = (
    ("access_audit_logs", AccessAuditLog),
    ("child_permission_events", ChildPermissionEvent),
)


class CleanupRefused(Exception):
    """拒绝执行：参数或保护规则不让删。库里什么都没动。"""


class ChainBroken(Exception):
    """清理前链就是坏的，或清理后不自洽。调用方必须 rollback。"""

    def __init__(self, report: dict, *, after_delete: bool):
        super().__init__(json.dumps(report, ensure_ascii=False, default=str))
        self.report = report
        self.after_delete = after_delete


def _orphan_user_ids(db: Session, doomed_ids: list[uuid.UUID] | None = None) -> list[uuid.UUID]:
    """删完之后，任何地方都不再引用的账号。

    保护规则只有一条：**还被「现存家庭」的数据引用的账号不能删**。
    历史证据表（审计、授权事件）里指向**已删家庭**的行不参与保护 —— 那些行会留下来，
    里面的 user_id 变成悬空引用，这和审计行处理 actor_user_id 是同一个道理（迁移 0020）。

    `doomed_ids` 给了就按「这些家庭即将删掉」算（dry-run 用），不给就按库里现状算（真删时用）。
    两条路径用同一条规则，dry-run 报的数字和真删的结果必须一致 —— 第一版就是这里不一致
    （dry-run 说清 63 个、真删只清了 1 个）。
    """
    existing = set(db.scalars(select(Family.id)).all())
    if doomed_ids:
        existing -= set(doomed_ids)
    if not existing:
        return []                     # 一个家庭都不剩？不可能走到这里；宁可什么都不删

    def referenced(model, user_col: str) -> set:
        return set(db.scalars(
            select(getattr(model, user_col)).where(model.family_id.in_(existing))
        ).all())

    protected: set = set()
    protected |= referenced(FamilyMember, "user_id")
    protected |= referenced(ChildProfile, "user_id")
    protected |= referenced(MemoryEvent, "reviewed_by")
    protected |= referenced(ChildPermissionGrant, "granted_by")
    protected |= referenced(ChildPermissionGrant, "revoked_by")
    protected |= referenced(FamilyInvite, "created_by")
    protected |= referenced(FamilyInvite, "used_by_user_id")
    protected |= referenced(ChildPermissionEvent, "actor_user_id")
    protected |= referenced(ChildPermissionEvent, "target_user_id")
    protected |= {f.console_owner_user_id for f in db.scalars(select(Family)).all()
                  if f.console_owner_user_id and f.id in existing}
    protected.discard(None)
    return [u.id for u in db.scalars(select(User)).all() if u.id not in protected]


def run(db: Session, keep_ids: list[uuid.UUID], *, dry_run: bool = False,
        keep_users: bool = False, prune_orphan_users: bool = False) -> dict:
    """按保留名单清理。**不 commit**：调用方负责（失败就 rollback）。

    `prune_orphan_users=True` 时，即使没有家庭要删也清孤儿账号
    （家庭已经清过、只剩下的孤儿账号就靠这个入口）。
    """
    if not keep_ids:
        raise CleanupRefused("至少要给一个 --keep（一个都不给等于清库）")

    # 1) 先验链：链是坏的就不动手
    before = audit_chain.verify_chain(db)
    if not before.get("ok"):
        raise ChainBroken(before, after_delete=False)

    families = db.scalars(select(Family)).all()
    keep = [f for f in families if f.id in keep_ids]
    missing = set(keep_ids) - {f.id for f in keep}
    if missing:
        raise CleanupRefused("这些家庭不存在：" + ", ".join(sorted(str(m) for m in missing)))
    doomed = [f for f in families if f.id not in keep_ids]
    for f in doomed:
        if f.console_password_hash:
            raise CleanupRefused(f"家庭「{f.name}」设了后台密码，不能删（它就是正在用的那个）")
    doomed_ids = [f.id for f in doomed]

    summary: dict = {
        "keep": [{"id": str(f.id), "name": f.name} for f in keep],
        "delete_families": [{"id": str(f.id), "name": f.name} for f in doomed],
        "chain_before": before,
    }

    if doomed_ids:
        # 2) 引用检查：保留家庭的记忆不能引用待删的记忆
        #    （corrected_from / superseded_by 是 SET NULL，删了会**改写**留下的数据）
        junk_mem_ids = set(db.scalars(
            select(MemoryEvent.id).where(MemoryEvent.family_id.in_(doomed_ids))).all())
        if junk_mem_ids:
            dangling = db.scalar(
                select(func.count()).select_from(MemoryEvent).where(
                    MemoryEvent.family_id.notin_(doomed_ids),
                    MemoryEvent.corrected_from.in_(junk_mem_ids)
                    | MemoryEvent.superseded_by.in_(junk_mem_ids),
                )
            ) or 0
            if dangling:
                raise CleanupRefused(
                    f"有 {dangling} 条保留家庭的记忆引用了待删记忆（删了会被 SET NULL 改写），请先人工处理")

        # 3) 数一遍
        counts: dict[str, int] = {}
        for name, model, col in _DELETE_ORDER:
            counts[name] = db.scalar(
                select(func.count()).select_from(model)
                .where(getattr(model, col).in_(doomed_ids))
            ) or 0
        counts["families"] = len(doomed)
        summary["counts"] = counts
        # 历史证据表：只报告「有多少行指向待删家庭」，一行都不删
        summary["history_rows_kept"] = {
            name: db.scalar(
                select(func.count()).select_from(model)
                .where(model.family_id.in_(doomed_ids))
            ) or 0
            for name, model in _HISTORY_TABLES
        }
        summary["audit_rows_total"] = db.scalar(select(func.count()).select_from(AccessAuditLog)) or 0
        summary["audit_rows_pointing_at_deleted_families"] = db.scalar(
            select(func.count()).select_from(AccessAuditLog)
            .where(AccessAuditLog.family_id.in_(doomed_ids))
        ) or 0
    else:
        summary["counts"] = {}
        summary["note"] = "没有要清理的家庭" + ("（本次只清孤儿账号）" if prune_orphan_users else "")

    # 孤儿账号：dry-run 与真删用同一条规则（都把待删家庭算作已删），报的数字必须一致
    orphans = [] if keep_users else _orphan_user_ids(db, doomed_ids or None)

    if dry_run:
        summary["dry_run"] = True
        if not keep_users:
            summary["orphan_users_would_delete"] = len(orphans)
        return summary

    if not doomed_ids and not prune_orphan_users:
        return summary            # 没有家庭要删、又没明确要求清孤儿账号：什么都不做
    if not doomed_ids and not orphans:
        summary["note"] = "没有要清理的家庭，也没有孤儿账号"
        return summary

    # 4) 真删：全部留在同一个事务里，验链通过才让调用方 commit
    if doomed_ids:
        for _name, model, col in _DELETE_ORDER:
            db.execute(delete(model).where(getattr(model, col).in_(doomed_ids)))
        db.execute(delete(Family).where(Family.id.in_(doomed_ids)))
    if orphans:
        summary["orphan_users_deleted"] = len(orphans)
        db.execute(delete(User).where(User.id.in_(orphans)))
    db.flush()

    after = audit_chain.verify_chain(db)
    if not after.get("ok"):
        raise ChainBroken(after, after_delete=True)
    summary["chain_after"] = after
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="清理历史测试家庭（历史证据表保留）")
    parser.add_argument("--keep", action="append", required=True, metavar="FAMILY_ID",
                        help="要保留的家庭 id，可重复给；至少一个")
    parser.add_argument("--dry-run", action="store_true", help="只数不删")
    parser.add_argument("--yes", action="store_true", help="真的删（不可逆）")
    parser.add_argument("--keep-users", action="store_true", help="不清理孤儿账号")
    parser.add_argument("--prune-orphan-users", action="store_true",
                        help="即使没有家庭要删，也清理孤儿账号（家庭已清过、只剩孤儿账号时用）")
    args = parser.parse_args(argv)

    if not args.dry_run and not args.yes:
        print("要么 --dry-run 看清楚，要么 --yes 真删（不可逆）", file=sys.stderr)
        return 2
    try:
        keep_ids = [uuid.UUID(x) for x in args.keep]
    except ValueError as exc:
        print(f"--keep 不是合法的 UUID：{exc}", file=sys.stderr)
        return 2

    db = SessionLocal()
    try:
        summary = run(db, keep_ids, dry_run=args.dry_run, keep_users=args.keep_users,
                      prune_orphan_users=args.prune_orphan_users)
        if not args.dry_run:
            db.commit()
        summary["audit_rows_after"] = db.scalar(select(func.count()).select_from(AccessAuditLog)) or 0
        print(json.dumps(summary, ensure_ascii=False, default=str))
        return 0
    except CleanupRefused as exc:
        db.rollback()
        print(f"拒绝执行（库里什么都没动）：{exc}", file=sys.stderr)
        return 2
    except ChainBroken as exc:
        db.rollback()
        stage = "清理后审计链不自洽" if exc.after_delete else "审计链现在就是坏的"
        print(f"{stage}，已整体回滚（库里什么都没动）：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        db.rollback()
        print(f"清理失败，已整体回滚（库里什么都没动）：{exc}", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
