# Security status

Implemented:

- Argon2 password hashing (pwdlib), 12-character password floor.
- Signed JWT access tokens (HS256); `JWT_SECRET` is validated at startup —
  shorter than 32 chars or still the `.env.example` placeholder refuses to boot.
- Authenticated API routes via `HTTPBearer`; missing/invalid token returns 401.
- Family membership lookup on every request; `family_id` is derived server-side or
  taken from `X-Family-Id` **after** verifying membership (403 otherwise).
- A user belonging to several families must name one explicitly (400) instead of
  silently defaulting to the oldest membership.
- Child profile creation restricted to `parent` / `guardian` roles.
- CORS locked to `CORS_ORIGINS` (was defined but never wired up before).
- No public database port in Compose; `backend/.dockerignore` keeps `.env` and
  `.venv` out of the image; the container runs as a non-root user.
- Automated tests: `backend/tests/` (auth, family isolation, role checks, CORS,
  config validation).

Not implemented: PostgreSQL RLS, rate limiting, email verification/recovery, MFA,
refresh-token rotation/revocation, production browser session strategy, consent
lifecycle, audit, data export/deletion, retention enforcement, TLS, monitoring,
production secret management, and tested backup/restore.

Do not commit .env. Do not use example secrets outside local development. Do not
enter real children's personal data in this prototype.
