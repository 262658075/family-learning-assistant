# 测试

```powershell
cd backend
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements-dev.txt
pytest
```

默认跑在 SQLite 内存库上（不需要 Docker / PostgreSQL）。
要跑真 PostgreSQL：设置 `TEST_DATABASE_URL`，夹具会先 drop 再 create 全部表。

## 覆盖的验收项

| 用例 | 文件 |
|---|---|
| 注册后恰好一个用户 / 家庭 / parent 成员关系 | `test_auth.py` |
| 重复邮箱（含大小写不同）→ 409 | `test_auth.py` |
| 错误密码 → 401；禁用用户 → 401 | `test_auth.py` |
| 未登录 / 伪造 token / 非 Bearer → 401 | `test_isolation.py` |
| 两个家庭互相读不到对方的孩子 | `test_isolation.py` |
| 改 `X-Family-Id` 切到别人家 → 403 | `test_isolation.py` |
| 多家庭成员不指定 → 400；指定后可用 | `test_isolation.py` |
| `collaborator` 不能建孩子档案 → 403 | `test_isolation.py` |
| 停用的孩子不出现在列表 | `test_isolation.py` |
| CORS 预检放行 / 陌生来源不放行 | `test_platform.py` |
| OpenAPI 是 http bearer（Swagger 能直接贴 token） | `test_platform.py` |
| 弱密钥 / 示例密钥拒绝启动 | `test_platform.py` |

## 还没覆盖

PostgreSQL 专有行为：`pgcrypto` 默认值、RLS、Alembic 迁移的 DDL 执行结果。
这些需要有 PG 的环境跑（或接进 CI 的 service container）。
