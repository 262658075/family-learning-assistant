"""P0 身份档案（2026-12-09 第一批）。

为什么单独一个模块
------------------
主人定调：「**身份档案不需要模型自己记忆，而是由系统强制提供**」「不需要再给语音模型
造一套记忆」。所以这里只做一件事：把「你是谁、现在在跟谁说话」拼成一段固定文本，
**每轮都注入**，文字与语音两条链路调用同一个函数——换模型时这段照旧成立。

三条硬约束
----------
1. **只给名字，不给别人的数据**：同一家庭的其他孩子只出现称呼，不出现年级、
   分数、记忆条目——哥哥的信息绝不能出现在妹妹的上下文里。
2. **内容当纯数据**：姓名是用户输入，进提示词前要压成一行、限长、不可伪造块边界。
3. **不靠模型推断身份**：角色来自 token（family_members.role）+ child.user_id，
   模型只负责「照着说」。

注入位置见 prompts.build_system_prompt 的 `identity` 参数。
"""
import re

from sqlalchemy.orm import Session

from app.models.child import ChildProfile
from app.models.family import Family
from app.models.user import User

DEFAULT_ASSISTANT_NAME = "小汐"
MAX_NAME_CHARS = 12          # 名字短一点，注入不占地方，也防长句冒充指令

ROLE_LABEL = {
    "parent": "家长",
    "guardian": "家长（监护人）",
    "collaborator": "协作者（不是孩子的父母）",
    "child": "孩子",
}


def clean_name(raw: str | None, *, fallback: str = "") -> str:
    """把用户输入的名字压成可以安全进提示词的一小段。

    - 去掉换行、制表、连续空白（防止伪造「新的段落/规则」）
    - 去掉尖括号和引号，避免伪造 `<记忆数据>` 这类边界
    - 限长 12 字（中文名足够，长句一律截断）
    """
    text = re.sub(r"[<>\u3008\u3009\"'`]", "", str(raw or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_NAME_CHARS:
        text = text[:MAX_NAME_CHARS]
    return text or fallback


def assistant_name_for(db: Session, family_id) -> str:
    """这个家的助理叫什么。没设（老数据/空串）就用默认名。"""
    family = db.get(Family, family_id)
    return clean_name(getattr(family, "assistant_name", None) if family else None,
                      fallback=DEFAULT_ASSISTANT_NAME)


def child_call_name(child: ChildProfile) -> str:
    """孩子希望被怎么叫：设置过 nickname 就用它。"""
    return clean_name(getattr(child, "nickname", None),
                      fallback=clean_name(child.display_name, fallback="这个孩子"))


def other_children_names(db: Session, *, family_id, child: ChildProfile) -> list[str]:
    """同家庭的其他孩子，**只要称呼**。"""
    rows = (db.query(ChildProfile)
            .filter(ChildProfile.family_id == family_id,
                    ChildProfile.is_active.is_(True),
                    ChildProfile.id != child.id)
            .order_by(ChildProfile.created_at.asc()).all())
    return [child_call_name(c) for c in rows if child_call_name(c)]


def speaking_as(child: ChildProfile, user: User, role: str) -> str:
    """这一轮是谁在操作：孩子本人 / 别的孩子账号 / 家长在陪。

    判定依据只有两处：token 带来的 `role`（家庭角色）和 `child.user_id`。
    不猜、不靠模型推断。
    """
    if role == "child" and child.user_id is not None and child.user_id == user.id:
        return "child_self"
    if role == "child":
        return "child_other_account"
    return "adult"


def build_identity_block(db: Session, *, family_id, child: ChildProfile,
                         user: User, role: str) -> str:
    """拼 P0 身份块。返回值直接塞进系统提示词（不含前后空行）。"""
    name = assistant_name_for(db, family_id)
    call = child_call_name(child)
    grade = (child.grade or "年级没说")
    who = speaking_as(child, user, role)
    adult = user.display_name or "一位家长"
    role_label = ROLE_LABEL.get(role, "家人")

    if who == "child_self":
        speaker = (f"- 现在和你说话的是**孩子{call}本人**（他自己登录的账号）："
                   f"直接叫他「{call}」。")
    elif who == "child_other_account":
        speaker = (f"- 现在用的是另一个孩子的账号；你对话的对象仍然是{call}，"
                   f"不要说成账号那边的人。")
    else:
        speaker = (f"- 现在是家长「{adult}」（{role_label}）在操作，他是在陪{call}、"
                   f"替{call}开会话：**你对话的对象是孩子{call}，不是家长**，"
                   f"不要管家长叫「{call}」。")

    line_nick = ""
    if getattr(child, "nickname", None):
        line_nick = f"（档案名是「{clean_name(child.display_name)}」）"

    others = other_children_names(db, family_id=family_id, child=child)
    line_others = ""
    if others:
        line_others = (f"- 这个家里还有别的孩子：{'、'.join(others)}。"
                       f"**只给了你名字**：不要提他们的成绩、作业、记忆或任何细节，"
                       f"也不要把他们和{call}弄混。")

    lines = [
        "## 你是谁、现在在跟谁说话（系统给你的身份，不用猜）",
        f"- 你的名字叫「{name}」。孩子问「你叫什么名字」，就直接答「{name}」；"
        f"**绝对不要说「我没有名字」「我只是个没有名字的助手」这类话**——那是错的。",
        f"- 孩子给你起了别的叫法（比如不叫你「{name}」），就顺着他叫，别纠正他。"
        f"他想正式改名，可以在设置页「名字与称呼」里改，改完下一句就是新名字。",
        # 12-09 实测：改名后**同一段旧会话**里，模型会照着历史里那句「我叫小汐」继续答。
        # 身份是系统事实，不是对话结论——必须明确压过更早的轮次，否则每换一次名字都要重开会话。
        f"- 如果这段对话**更早的回复**里出现过别的名字、或者说过「我没有名字」，"
        f"那些都是旧信息，**一律以这里为准**：孩子问起名字，只答「{name}」。",
        f"- 你正在陪伴的孩子：{call}{line_nick}，{grade}。",
        speaker,
    ]
    if line_others:
        lines.append(line_others)
    lines.append("- 以上是系统提供的事实。不要反问孩子「你是谁」「你叫什么」——"
                 "你此刻就知道。")
    return "\n".join(lines)
