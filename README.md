# 家庭学习助理

> Family Learning Assistant · 一个本地优先的家庭 AI 学习助理。

> A local-first AI learning companion for families. Parent setup, child chat,
> assessments, diagnosis, and review — the learning record stays with the family.

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE)
[![Status: alpha](https://img.shields.io/badge/status-alpha-orange.svg)](#status)

**这是一个开源原型，不是可以直接服务真实儿童的生产系统。** 在完成权限、审计、内容安全、数据导出/删除和并发验收之前，请不要录入真实儿童的个人资料。

## 它是什么

不是“永远知道答案”的答题机器，而是一个知道什么时候回答、什么时候引导、什么时候承认不知道的家庭学习助理。

- **孩子端**：手机浏览器打开就能对话、做练习、查看自己的错题回顾。
- **家长端**：创建孩子档案、出摸底卷、看诊断报告和逐题对照。
- **学习闭环**：摸底 → 作答 → 自动诊断 → 错题回顾。
- **本地优先**：Docker Compose 跑在家里的电脑上；模型 API Key 只在服务端。
- **记忆可审核**：模型只能提出记忆候选，家长确认后才进入长期记忆。
- **可选语音**：本地 TTS / 浏览器语音回退；不配置也能用文字。

## 架构

```text
┌─────────────────────┐        HTTPS / LAN        ┌──────────────────────┐
│  Parent / Child     │ ────────────────────────▶ │  Caddy (optional)    │
│  browser            │                           └──────────┬───────────┘
└─────────────────────┘                                      │
                                                             ▼
                                                   ┌──────────────────────┐
                                                   │  FastAPI             │
                                                   │  auth / family /     │
                                                   │  chat / assessment   │
                                                   └───────┬──────┬───────┘
                                                           │      │
                                            ┌──────────────▼─┐  ┌─▼────────────────┐
                                            │ PostgreSQL 17  │  │ AI provider      │
                                            │ learning data  │  │ OpenAI-compatible│
                                            └────────────────┘  └──────────────────┘
                                                           │
                                                   ┌───────▼────────┐
                                                   │ Local TTS      │
                                                   │ (optional)     │
                                                   └────────────────┘
```

- 单体 FastAPI + PostgreSQL；SQLAlchemy 2 + Alembic。
- 浏览器只调用后端；供应商 Key 不下发到浏览器。
- 家庭隔离在应用层完成；**PostgreSQL RLS 尚未实现**，多家庭生产部署前必须补。

更完整的设计见：

- [产品原则](docs/PRODUCT.md)
- [架构说明](docs/ARCHITECTURE.md)
- [教育设计](docs/EDUCATION-DESIGN.md)
- [记忆架构](docs/MEMORY-ARCH.md)
- [儿童访问设计](docs/CHILD-ACCESS-DESIGN-v2.md)
- [安全现状](SECURITY.md)

## 快速开始

要求：Docker + Docker Compose；Windows 建议 WSL2 Docker Engine。

```bash
git clone <this-repo>
cd family-learning-assistant
cp .env.example .env
```

编辑 `.env`，至少改掉：

```dotenv
POSTGRES_PASSWORD=change-this
JWT_SECRET=replace-with-at-least-32-random-bytes
```

启动：

```bash
docker compose up --build -d
docker compose logs -f api
```

入口：

- API 文档：`http://localhost:8000/docs`
- 健康检查：`http://localhost:8000/health`
- 家长端：`http://localhost:8000/parent`
- 孩子端：`http://localhost:8000/child`

首次使用在 Swagger 调 `POST /api/v1/auth/register` 建家长账号；孩子的账号由家长端创建。

### 配置 AI

`.env` 里二选一：

```dotenv
# 火山方舟（默认）
AI_PROVIDER=ark
ARK_API_KEY=
ARK_BASE_URL=https://ark.cn-beijing.volces.com/api/plan/v3
ARK_MODEL=ark-code-latest

# 或 DeepSeek 官方
# AI_PROVIDER=deepseek
# DEEPSEEK_API_KEY=sk-...
# DEEPSEEK_BASE_URL=https://api.deepseek.com/v1
# DEEPSEEK_MODEL=deepseek-chat
```

Key 只放在服务端 `.env`，不要写进前端、截图或提交记录。

### 可选：本地 TTS

`tts` 容器默认不随主服务启动，且语音模型不放入 Git 仓库（体积大、许可需单独确认）：

```bash
docker compose up -d tts
```

也可以不启用，前端会回退到浏览器语音。模型放置位置见 `backend/tts_service/voices/README.md`。

### 局域网 HTTPS

`Caddyfile` 使用 Caddy 本地 CA。把 `.env` 里的 `LAN_HOST` 改成家里电脑的局域网地址：

```dotenv
LAN_HOST=192.168.1.10
```

然后访问 `https://<LAN_HOST>`，手机按提示安装本地 CA。默认 `localhost` 只适合本机调试。

## 测试

```bash
cd backend
pytest
```

测试使用 SQLite 测试库；PostgreSQL 相关用例需要单独的测试数据库。测试全绿不代表生产安全，尤其不代表 RLS、并发和真实数据合规已经验收。

## 状态与限制

这是 **alpha** 版本，当前重点是“把闭环跑通”：

- 已覆盖：家庭隔离、孩子档案、连续对话、年龄分档、家长端、摸底卷、自动诊断、错题回顾、记忆候选审核、基础语音链路。
- 未完成：PostgreSQL RLS、完整审计保留策略、邀请码限速、数据导出/删除的完整流程、并发全场景验收、手机/Safari 真机矩阵、生产级备份恢复。
- **不要**把本项目直接暴露到公网；默认建议只在家里的局域网使用。
- **不要**用真实儿童资料做公开 demo、截图或 issue 附件。

## 参与贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)。提交前请不要带入 `.env`、证书、数据库、真实聊天记录或儿童个人信息。安全问题请按 [SECURITY.md](SECURITY.md) 私下报告，不要开公开 issue。

## License

代码以 **GNU Affero General Public License v3.0** 发布，见 [LICENSE](LICENSE)。如果你修改后把它作为网络服务提供给他人使用，需要按 AGPL 提供对应源码。

第三方组件说明见 [LICENSES](LICENSES/)；可选的 Piper 语音模型不随仓库分发，使用前请自行确认模型许可。
