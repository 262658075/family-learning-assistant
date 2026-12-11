# Security Policy

## Status

Project Companion is an **alpha, local-first prototype**. It is not ready for
public internet exposure or for storing real children's personal data.

Before any production-like use, the project still needs work on:

- PostgreSQL Row Level Security (RLS) and cross-family isolation tests
- rate limiting and abuse controls
- consent / guardian-authorization lifecycle
- content safety and incident handling
- data export, deletion and retention enforcement
- audit retention and tamper resistance
- production secret management, TLS and monitoring
- concurrency and backup/restore testing on real hardware

See `docs/SECURITY.md` for the current implementation notes and gaps.

## Reporting a vulnerability

Please **do not open a public issue** with exploit details or real data.

Use GitHub's private vulnerability reporting for this repository
(Security → Report a vulnerability). If that is unavailable, open a minimal
public issue asking for a private contact channel, without technical details.

Please include:

- affected version / commit
- a minimal reproduction
- impact and whether family isolation or child data is involved
- any suggested fix

## Scope

In scope: authentication/authorization flaws, cross-family data access,
prompt-injection paths that cross an authorization boundary, secret leakage,
unsafe default configuration, and data-deletion failures.

Out of scope: missing production features already listed above, model answer
quality, and issues that require a compromised host or already-leaked API key.

## Never include

- real `.env` files, API keys, cookies or JWTs
- real children's names, conversations, answers or reports
- local IP addresses or certificates
- database dumps

Use synthetic data in every report and screenshot.
