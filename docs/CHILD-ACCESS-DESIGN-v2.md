# 孩子级访问控制 v2.0

> 状态：**已拍板 · 冻结 v2.0**（2026-12-06 12:20，主人「按建议走」，六条逐条确认）
> 基线：v1.0 已拍板「角色 ≠ 孩子级权限」；v2.0 补充成员生命周期、授权主体、建档人默认权限拆分与孩子账号。
> 落地：迁移 `0008`–`0011`，`pytest` 89 passed，真 PG 实测（见文末「落地记录」）。

## 版本历史

| 版本 | 日期 | 变更 |
|---|---|---|
| v1.0 | 2026-12-06 09:50 | 五项权限、默认拒绝、建档人自授五项、三条产品决策拍板 |
| v2.0 | 2026-12-06 12:20 | 成员生命周期、授权主体改 `family_member_id`、拆开建档人默认权限、新增 `manage_permissions` 与孩子账号（主人确认） |

## 一、v1.0 保留不动的

1. **角色 ≠ 权限**：`parent` / `guardian` 不自动拥有任何孩子的 `read_chat`。
2. **五项旧权限语义不变**，另加第六项 `manage_permissions`。
3. **默认拒绝**：无授权 = 拒绝；撤销/过期/成员停用/孩子停用 = 拒绝；JWT 不放权限。
4. **授权事件只追加**，可审计。
5. **三条产品决策**（年龄分档、建档人授权、安全事件独立升级）不变，详见 v1.0。

## 二、v2.0 要解决的五个缺口

| # | 缺口 | 后果 |
|---|---|---|
| 1 | `family_members` 只有删除 = 退出 | 退出史不可审计；「退出再加入」无法区分 |
| 2 | 授权绑 `user_id` | 退出再加入，旧授权复活（交接单第 49 行） |
| 3 | 没有 `manage_permissions` | `manage_profile` 兼任授权管理，一人可同时改档案和发权 |
| 4 | 孩子没有账号模型 | DEMO 的「孩子独立登录」没有支撑 |
| 5 | `child_profiles` 没有 `created_by` | 「谁是建档人」无法判定，收窄 0006 也缺依据 |

## 三、成员生命周期

```
加入家庭 ──> family_members.left_at = NULL（在职）
   │
   ├─ 退出 ──> left_at = now()（行保留，授权立即失效）
   └─ 重新加入 ──> 新的一行 family_members（新 id）
```

- 唯一约束：`(family_id, user_id) WHERE left_at IS NULL` 部分唯一索引。
- **授权跟着 `family_member_id` 走**：退出后旧 member_id 的授权全部失效；重新加入是新 member_id，旧授权不复活。
- 删除家庭/用户时的级联保持现状（整段删除是产品策略）。

## 四、授权主体迁移

`child_permission_grants.user_id` → `family_member_id`（FK `family_members.id`，ON DELETE CASCADE）。

- 回填：`grants JOIN family_members ON (family_id, user_id) WHERE left_at IS NULL`。
- 唯一索引 `uq_active_grant` 改为 `(child_id, family_member_id, permission) WHERE revoked_at IS NULL`。
- 事件表 `child_permission_events.target_user_id` 保留（审计要记「人」），另加 `target_member_id` 可空，便于追溯成员关系。

## 五、六项权限与默认矩阵

| 权限 | 含义 | 建档人默认 | 孩子本人 | 其他成员默认 |
|---|---|---|---|---|
| `manage_profile` | 改档案、启停 | ✅ 自动 | ❌ | ❌ |
| `manage_permissions` | 给别人授权/撤权 | ✅ 自动 | ❌ | ❌ |
| `create_chat` | 建会话 | ❌ | ✅ 对自己 | ❌ |
| `send_message` | 发消息 / 触发记忆提案 | ❌ | ✅ 对自己 | ❌ |
| `read_chat` | 读原始会话 | ❌（需显式授） | ✅ 对自己 | ❌ |
| `review_memory` | 审核记忆 | ❌（需显式授） | ❌ | ❌ |

关键变化：**建档人不再自动拿到聊天三权与审核权**。代价是建档人要在授权页给自己勾上 `read_chat` 才能看聊天——这是有意的摩擦，不是 bug。

## 六、首个授权管理员与防死锁

1. 创建家庭/建档的人 → 自动获得 `manage_profile` + `manage_permissions`（写 grant + 事件，basis=`creator`）。
2. 授予别人 `manage_permissions` 需要自己已有 `manage_permissions`（不能自授）。
3. **不能撤销最后一个 `manage_permissions` 持有者**（否则家庭失去管理能力）→ 返回 409，提示先授权给别人。
4. 成员退出时，如果他是唯一的 `manage_permissions` 持有者 → 拒绝退出并提示先转移（v1 的简单策略）。
5. 孩子永远不能持有 `manage_permissions` / `manage_profile`。

### 6.1 自我授予敏感权限（规则 C，2026-12-06 拍板）

有 `manage_permissions` 的人**可以**给自己授予 `read_chat` / `review_memory`，但必须：

- 请求显式传 `confirm_self_grant=true`；
- 写明理由（至少 5 字）；
- 事件里 `authorization_basis='self_grant'`；
- 孩子端能看到「谁有我的聊天读取权 / 记忆审核权」（阶段 3 实现）。

为什么不做「完全禁止」：家庭只有一个管理员时会死锁（没人能批），而且管理员开个小号再授权给自己就能绕过——禁止只是难看，拦不住。真正有效的是「默认不自动给 + 每次动作留痕 + 孩子可见」。

**已知边界**：这条规则防的是「无意中获得」，不是「管理员有意作弊」；后者需要独立的家庭恢复码/监护流程，留到 v3。

### 6.2 历史建档人来源（审查意见 A，迁移 0012）

0008 回填的 `created_by_member_id` 用的是「该家庭最早加入的成员」——这是**推测**，不能当已验证的建档人。
如果真实建档人不是最早成员，0011 就会把管理权授错人。

修正（迁移 0012）：

- `child_profiles.created_by_source`：`verified`（应用层创建时写入）/ `backfill_guess`（迁移推测）；
- 撤销所有「基于推测建档人」的 `manage_profile` + `manage_permissions`（写 revoke 事件）；
- 改由**家庭创建者**持有管理两项（注册时必然同时建 user/family/member，顺序可确认），basis=`creator`；
- 不直接撤销了事的原因：撤销后没人能管这个孩子，系统会死锁。

实测（2026-12-06）：14 个孩子全部 `backfill_guess`；管理权全部归家庭创建者；没有孩子失去管理员。

**遗留**：当前没有「确认/更正建档人」的 API。真实建档人需要人工指认时，由家庭创建者在授权页转移管理权即可（现有接口已支持）。

## 七、孩子账号

### 7.1 数据模型

- `child_profiles.user_id`（UUID，UNIQUE，可空，FK users ON DELETE SET NULL）——孩子登录账号 1:1。
- `child_profiles.created_by_member_id`（UUID，可空，FK family_members）——建档人，收窄 0006 的依据。
- `family_members.role` 的 CHECK 加 `'child'`。

### 7.2 创建流程

1. 家长（有 `manage_profile`）创建孩子档案，可选填「孩子登录账号 + 初始密码」。
2. 若填了：创建 `users` 行（role=`child`），建 `family_members`（role=`child`），回填 `child_profiles.user_id`。
3. 自动授予孩子本人三项：`create_chat` / `send_message` / `read_chat`，basis=`self`。
4. 不授予 `manage_profile` / `review_memory` / `manage_permissions`。

### 7.3 停用与退出的区别（审查意见 C）

「停用账号」不等于「退出家庭」，两者改的是不同状态：

| 操作 | 改哪个状态 | 能否恢复 |
|---|---|---|
| 暂停登录 | `users.is_active = false` | 能（改回 true） |
| 恢复登录 | `users.is_active = true` | — |
| 正式退出家庭 | `family_members.left_at = now()` | 只能重新加入（新 member 行） |
| 重新加入家庭 | 新建 `family_member` | 不继承旧授权 |

- 孩子忘记密码 → 停用/重置，**不退出家庭**；
- 家长暂时停用孩子账号 → 仍保留成员关系与授权；
- 孩子正式退出 → 才写 `left_at`。
- 已实现（2026-12-06）：`POST /children/{id}/account/status`（停用/恢复）、
  `POST /children/{id}/account/password`（重置）；停用后旧 Token 立即 401。

### 7.4 孩子能看到敏感授权（审查意见 D）

`GET /children/{child_id}/sensitive-permissions`：

- 孩子本人可看「谁有我的 `read_chat` / `review_memory`」；
- 有 `review_memory` 的家长也能看；
- 返回：谁、什么权限、授于何时、理由、依据（`self_grant` / `manual` / `creator`）、是否有效。

这让规则 C 从「数据库里一个字符串」变成孩子可监督的机制。

### 7.5 孩子账号停用/退出的边界

- 孩子只能看到自己的档案、自己的会话、自己的记忆；
- 孩子不能改自己的年级/档案（防「自己给自己改难度」）；
- 孩子不能审核自己的记忆（审核 = 成年人确认）；
- 孩子账号停用/恢复走 `users.is_active`；正式退出才走 `left_at`。

## 八、迁移计划（**只列清单，不执行**）

| 迁移 | 内容 | 回填口径 |
|---|---|---|
| `0008_member_lifecycle` | `family_members.left_at` + 部分唯一索引；`child_profiles.created_by_member_id` | `created_by_member_id` 按「该家庭最早加入的成员」近似（历史数据无准确来源，标注 `backfill`） |
| `0009_grant_subject` | 授权加 `family_member_id`，回填后删 `user_id`；唯一索引改列；事件表加 `target_member_id` | join `family_members` on (family_id,user_id) where left_at is null |
| `0010_child_accounts` | `child_profiles.user_id`；`family_members.role` CHECK 加 `child` | 不回填（现有孩子没有账号） |
| `0011_narrow_backfill` | 收窄 0006 的 70 条 backfill 授权 | 只保留建档人的 `manage_profile` + 补 `manage_permissions`；其余 backfill 全部 `revoked_at` + 写 `revoke` 事件，`reason='v2 收窄：建档人不默认持有聊天/审核权'` |

**收窄前必须先确认**：现有 demo 数据里有 14 个孩子、4 个用户，收窄后演示协作者会失去现有可见性，需要重新授权一次。这是预期行为，不是数据丢失。

## 九、已拍板清单（2026-12-06 12:20）

1. ✅ 成员退出用 `left_at`（保留行）
2. ✅ 授权主体改 `family_member_id`
3. ✅ 建档人默认只要 `manage_profile` + `manage_permissions`（取消聊天三权与审核权）
4. ✅ 孩子账号用 `child_profiles.user_id` + `role='child'`
5. ✅ 收窄 0006：只保留建档人管理权，其余 backfill 一律撤销并留事件
6. ✅ 最后一个 `manage_permissions` 持有者不许退出/被撤（防死锁）

## 十、验收（迁移落地后）

- 成员退出再重新加入：旧授权全部失效，新 member_id 下没有任何旧授权。
- 撤销 `read_chat` 后，下一次请求 403。
- 孩子登录只能看自己；访问别的孩子 404/403。
- 建档人不勾 `read_chat` 时，读聊天 403；勾上后 200。
- 最后一个 `manage_permissions` 持有者尝试撤销自己 → 409。
- `pytest`（SQLite）与真 PG 集成测试同时通过。

## 十一、实施补充验收规则（2026-12-06 外部审查，A–D）

| 规则 | 要求 | 落地 |
|---|---|---|
| A | 历史推测的 creator 不自动获得管理权 | 迁移 0012：撤销推测管理权，改由家庭创建者持有；`created_by_source` 区分 verified/backfill_guess |
| B | `grant_all()` 不得绕过自我授予规则 | `grant_all()` 只做迁移/测试用途，**没有 API 暴露**；`grant()` 在 Service 层校验孩子角色 |
| C | 账号停用与成员退出分离 | 文档 7.3；停用改 `users.is_active`，退出才写 `left_at`；API 待阶段 2 |
| D | 孩子可查看敏感授权明细 | `GET /children/{id}/sensitive-permissions`，孩子本人与 `review_memory` 家长可看 |

另：**跨孩子管理隔离**已用测试钉住——A 孩子的管理员不能给 B 孩子发权；Service 层 `grant()` 也拒绝给孩子授管理/审核权（纵深防御）。

## 十二、落地记录（2026-12-06 13:00）

| 项 | 结果 |
|---|---|
| 迁移 | `0007 → 0012_creator_provenance` 真 PG 执行成功 |
| 历史建档人 | 14 个孩子全部 `created_by_source=backfill_guess`；管理权改由家庭创建者持有（basis=creator）；无孩子失去管理员 |
| 回填 | 授权表只剩 `family_member_id`；`manage_profile`/`manage_permissions` 各 14 条有效 |
| 测试 | SQLite **104 passed**（6 skipped）/ 真 PG **104 passed**（含 6 个并发用例） |
| 新增接口 | `GET /children/{id}/sensitive-permissions`（规则 D） |
| 端到端 | 建档人默认只有管理两项；孩子独立登录只看自己；规则 C 自我授权需确认；撤销最后一个管理权 → 409 |

**已知偏差（记下来，不假装）**：
- 「授权事件只追加」触发器让端到端测试家庭的事件无法随家庭删除（事件无 FK、且禁 DELETE），属于有意保留的审计数据。
- `0011` 的 downgrade 是空实现：撤销掉的授权不会因降级恢复，数据收窄不可逆。
- SQLite 与 PG 的部分唯一索引现在都带 `WHERE`（模型里同时写了 `postgresql_where` 和 `sqlite_where`），两边行为一致。

## 十三、敏感数据访问审计（2026-12-06 第十九批）

表 `access_audit_logs`：`actor_user_id` / `child_id` / `action` / `target_type` / `target_id` / `authorization_basis` / `result` / `created_at`。

**当前覆盖范围（不许夸大）**：

- ✅ `read_conversations`（列会话）与 `read_messages`（读原文）——成功与 403 被拒都记；
- ❌ 记忆审核（accept/reject）、纠正、待审核记忆的读取——**尚未接入**；
- ❌ 其他读取孩子资料的接口——尚未接入。

**边界说明**：

- 审计只记元数据，**不复制聊天/记忆正文**；结构上就没有正文列；
- 到达授权检查的请求才留痕：资源不存在/跨家庭会先 404，不产生 denied 记录（对外统一 404，不泄露存在性）；
- 审计写入失败时**读取接口失败关闭**（抛错、不返回内容）；
- 删除家庭/孩子会级联删除审计（`ON DELETE CASCADE`）；账号删除后 `actor_user_id` 变 NULL，只保留行为；
- **无数据库级防篡改**：拥有数据库权限的人仍可改/删。局域网 DEMO 接受，但不要称它为防篡改审计；
- `audit_service.list_access()` 只是数据读取函数，**权限检查在接口层**；新调用方必须先鉴权。
