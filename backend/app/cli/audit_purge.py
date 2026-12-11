"""审计保留策略清理（容器内跑）：

    docker compose exec -T api python -m app.cli.audit_purge --days 365
    docker compose exec -T api python -m app.cli.audit_purge --days 365 --dry-run
    docker compose exec -T api python -m app.cli.audit_purge --verify

只删**最老的连续前缀**，并留下锚点，删完链仍然可以完整校验（见 audit_chain.py）。
下限 30 天：清理是不可逆的，不给「手滑把审计全清了」留口子。
"""
import argparse
import json
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app.core.database import SessionLocal
from app.models.access_audit import AccessAuditLog
from app.services import audit_chain

MIN_DAYS = 30


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="审计保留策略清理")
    parser.add_argument("--days", type=int, default=365, help=f"保留最近多少天（至少 {MIN_DAYS}）")
    parser.add_argument("--dry-run", action="store_true", help="只数不删")
    parser.add_argument("--verify", action="store_true", help="只做哈希链自检")
    args = parser.parse_args(argv)

    db = SessionLocal()
    try:
        if args.verify:
            report = audit_chain.verify_chain(db)
            print(json.dumps(report, ensure_ascii=False, default=str))
            return 0 if report.get("ok") else 1

        if args.days < MIN_DAYS:
            print(f"保留天数至少 {MIN_DAYS} 天（你给的是 {args.days}）", file=sys.stderr)
            return 2

        cutoff = datetime.now(timezone.utc) - timedelta(days=args.days)
        if args.dry_run:
            would = db.scalar(
                select(func.count()).select_from(AccessAuditLog)
                .where(AccessAuditLog.created_at < cutoff)
            ) or 0
            total = db.scalar(select(func.count()).select_from(AccessAuditLog)) or 0
            print(json.dumps({"dry_run": True, "retention_days": args.days,
                              "would_delete": would, "total_rows": total},
                             ensure_ascii=False))
            return 0

        try:
            result = audit_chain.purge_older_than(db, days=args.days)
            db.commit()
        except Exception as exc:
            # 清理是破坏性的：任何一步不对都整体回滚，锚点也不留
            db.rollback()
            print(f"清理失败，已回滚（库里什么都没动）：{exc}", file=sys.stderr)
            return 1
        report = audit_chain.verify_chain(db)
        print(json.dumps({"purge": result, "verify": report},
                         ensure_ascii=False, default=str))
        return 0 if report.get("ok") else 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
