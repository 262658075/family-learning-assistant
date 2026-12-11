"""密码长度策略（12-07 主人拍板）。

- **家庭后台密码 / 家长账号密码：至少 12 位** —— 它能看所有孩子的聊天与记忆。
- **孩子账号密码：至少 6 位** —— 孩子要能自己改、记得住；默认密码 `123456` 正好 6 位。

为什么不一样：后台密码是「全家唯一的钥匙」，猜中就等于拿到所有孩子的私聊；
孩子密码只能进孩子自己的会话，猜中也只是孩子自己的数据，而且默认就要好记。
真正要防的不是孩子密码被猜，是**无限次尝试** —— 那是登录退避的事（见 login_backoff）。
"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.family import FamilyMember

CHILD_PASSWORD_MIN = 6
ADULT_PASSWORD_MIN = 12
CONSOLE_PASSWORD_MIN = 12


def is_child_account(db: Session, user) -> bool:
    """这个账号在任何家庭里是孩子角色吗（只看没退出的成员关系）。"""
    return db.scalar(
        select(FamilyMember.id).where(
            FamilyMember.user_id == user.id,
            FamilyMember.role == "child",
            FamilyMember.left_at.is_(None),
        )
    ) is not None


def min_length_for(db: Session, user) -> int:
    """改自己密码时的最小长度：孩子 6 位，成年人 12 位。"""
    return CHILD_PASSWORD_MIN if is_child_account(db, user) else ADULT_PASSWORD_MIN
