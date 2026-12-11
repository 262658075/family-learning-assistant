# MEMORY-ARCH — 记忆底座（P0 身份档案 / P1 会话 / P2 长期 / P3 事件）

> 2026-12-09 主人定调：**记忆是整个 Project Companion 的底座，不属于任何一个模型**。
> 模型可换（DeepSeek 文字 / doubao-seed-2.0-mini 全模态 / 未来第三个），孩子的成长记录不跟着模型走。
> 本文是设计定稿草案；实现按阶段验收，每阶段只动这一层。

## 一句话

模型只负责「这一轮怎么回答」，**记忆由本地服务端统一提供**：身份档案每轮强制注入，会话与长期记忆按优先级检索，原始事件永久留存。

## 四层与优先级

| 层 | 内容 | 何时进上下文 | 存储 |
|---|---|---|---|
| **P0 身份档案** | 当前是谁在说话（孩子/家长/协作者）、孩子怎么被称呼、助手自称什么、家庭角色 | **每轮必注入**（几十字） | `family_members.role` + `child_profiles` + `families.assistant_name`（待新增） |
| **P1 会话记忆** | 当前会话最近 20 条 + 上一会话滚动摘要 | 每轮 | `messages` + `conversation_summaries`（待新增） |
| **P2 长期学习记忆** | 知识薄弱点/掌握情况、习惯、兴趣、目标（带来源与日期，仅 accepted） | 每轮，最多 10 条，**按话题相关性挑**，不是按时间 | `memory_events`（已有）+ `memory_candidates`（待新增） |
| **P3 原始事件** | 对话、考试、批改、学习活动原文 | 需要时检索（时间/类型/关键词） | `messages` / `assessments` / `attempt_answers`（已有）→ 视图 `events`（待新增） |

## 硬规矩（与主人对齐）

1. **不让被接入的模型承担长期记忆判断权**。模型只产出观察候选（`content + quote + confidence`），写不写、升级、作废由本地记忆管理器按规则决定，家长保留否决权。
2. **单次事件不升长期**。`evidence_count >= 3` 或跨 ≥ 2 天重复出现，才进 accepted；矛盾的新证据用 `superseded_by` 覆盖旧结论，**不永久保留错误判断**。
3. **语音与文字共享同一套**。写同一张 `messages`、读同一套 `accepted_memories`、用同一个 `build_system_prompt`；换模型只换生成端。
4. **不得假设模型支持消息结构**。记忆与摘要由服务端拼成纯文本注入它支持的输入格式（实测 ark 全模态走 `chat/completions`，system + history 可注入）。
5. **隔离按 (family_id, child_id) 双过滤**，会话绑定 child_id；哥哥的名字、分数、记忆不得出现在妹妹的上下文里。
6. **身份档案不是模型记出来的**，是系统强制提供的；模型不许靠「回忆」补全称呼。

## 现状盘点（2026-12-09 实测）

已达标：
- 语音/文字共用 `messages` 与 `accepted_memories`（`chat.py` voice_chat 357-368 与文字路径同一取法）
- `memory_events` 写入→审核→读取（只读 accepted）、`superseded_by` 列、双过滤
- 家庭角色体系（实测 2 parent / 2 child / 1 collaborator；小明、小红都有自己账号）

缺口：
- P1 只有 20 条消息滑动窗口，无摘要，换会话归零
- P2 全库仅 4 条（2 accepted / 2 pending），57 条孩子消息只产 4 条提案；无证据累积、无自动 supersede、无时间衰减；检索按 `created_at desc` 不是相关度
- P3 有原始记录但没有统一检索视图

## 第一阶段（P0）落地记录：2026-12-09

改动清单（只动身份信息与提示词，未碰语音播放/ASR/批改/长期记忆逻辑）：

| 位置 | 改了什么 |
|---|---|
| `models/family.py` | 新增 `families.assistant_name`（默认「小汐」） |
| `models/child.py` | 新增 `child_profiles.nickname`（孩子想被怎么叫，空则用 display_name） |
| `migrations/versions/0025_identity_names.py` | 两列的迁移（已执行，`alembic current` = 0025 head） |
| `ai/identity.py`（新） | `build_identity_block()`：一句话拼出「你是谁、在跟谁说话、还有谁」；`clean_name()` 压行限长，防伪造块边界 |
| `ai/prompts.py` | `build_system_prompt(..., identity=)` 在首行后注入身份块；`DEFAULT_MEMORY_SCOPE` 不再写「也没有长期记忆」 |
| `api/v1/chat.py` | 文字路径与 `voice_chat()` **同一个** `build_identity_block()` |
| `api/v1/children.py` | `GET/PATCH /children/{id}/identity`（家长/监护人/孩子本人可写，协作者有 `send_message` 可读） |
| `static/child.html` | 菜单新增「名字与称呼」页，两个输入框直接保存 |

**实测证据（真库真模型，2026-12-09 12:3x）**：
- 问「你叫什么名字」→「我叫小汐。你叫小明，对吧？」（改名前）
- 改名成「豆包」后**同一段旧会话**再问 →「我这边显示的名字是豆包。刚才说成小汐，是我说错了」
- 新开一个会话问 →「你叫我豆包就行」（证明不是靠上一轮记忆）
- 换到 `小红` 账号 →「我叫豆包。现在是在跟小红说话」；小明的身份块里只出现「小红」这个名字，**没有**他的年级
- 家长（`parent` 角色）视角的身份块写的是「你对话的对象是孩子小明，不是家长」

**踩到的坑（已修，写在这里防回归）**：改名只会改系统提示，但**同一段会话的历史里还留着旧答案**——第一次实测时模型照旧说「我叫小汐呀」。修法是身份块里明确一句「更早的回复里出现过别的名字/说过自己没有名字，都以这里为准」。没有这条，每改一次名都得让孩子重开会话。

下一步（未做，按主人节奏）：第二阶段跨会话摘要（等身份系统稳定）；第三阶段事件检索先只审设计。
