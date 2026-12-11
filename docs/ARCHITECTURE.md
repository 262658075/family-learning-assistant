# Architecture

## Shape

```text
browser (parent / child)
        │  HTTPS, same-origin static pages
        ▼
   Caddy (optional LAN TLS)
        │
        ▼
FastAPI modular monolith ──────▶ PostgreSQL 17
        │                         families, members,
        │                         children, messages,
        │                         assessments, memory
        ├──────────────▶ AI provider (OpenAI-compatible HTTP)
        ├──────────────▶ ASR (optional; local or cloud)
        └──────────────▶ TTS (optional; local container or browser fallback)
```

One FastAPI application and one PostgreSQL database keep the first version
deployable on a single home machine. There is no separate job queue or
microservice layer yet.

## Request boundaries

- Browser clients only call the backend. Provider API keys never reach the
  browser.
- The authenticated user's family membership is resolved server-side on every
  request. `X-Family-Id` is accepted only after membership verification.
- Child data access goes through role checks and family scoping. A user in more
  than one family must name the active family explicitly.
- Prompt construction, memory retrieval and provider calls happen in the
  backend; provider responses are stored as messages, not trusted as commands.
- AI memory writes are proposals. They are not accepted without a parent or
  guardian review.

## Data and migrations

- SQLAlchemy 2 models describe the schema; Alembic tracks every migration.
- Historical answers and review events are append-only in the domain model.
- The current prototype uses application-level family filtering, **not**
  PostgreSQL RLS. RLS and cross-family tests are required before production.
- Backups, retention and export/deletion are not yet a complete data lifecycle.

## Optional services

- `tts` is an optional local speech container. If absent, the frontend falls
  back to browser speech.
- Caddy is optional for local HTTPS. It uses Caddy's local CA and a configured
  `LAN_HOST`; it is not a public-internet reverse proxy.

## What this architecture is not

- Not multi-tenant SaaS.
- Not a public-internet deployment recipe.
- Not a claim that application-level checks equal database isolation.
- Not a replacement for consent, content safety and child-data compliance work.
