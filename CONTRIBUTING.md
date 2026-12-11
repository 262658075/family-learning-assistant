# Contributing

Thanks for taking a look. This is an early, opinionated project; small and
well-explained changes are easier to review than broad rewrites.

## Before you start

- Read `README.md` and `docs/PRODUCT.md`.
- For a non-trivial change, open an issue first describing the user problem.
- Never commit real `.env` files, API keys, certificates, database dumps,
  children's conversations, or screenshots containing personal data.
- Use synthetic names and data in tests and examples.

## Development

```bash
cp .env.example .env
# change POSTGRES_PASSWORD and JWT_SECRET
docker compose up --build -d
cd backend
pytest
```

If you touch the schema, add an Alembic migration and a test. If you touch a
permission boundary, add a negative test (the case that should be rejected).

## Pull requests

Please keep a PR focused on one problem and include:

1. what problem it solves;
2. what changed;
3. how you tested it;
4. known limitations or follow-ups.

## Code of conduct

Be direct about code, generous about people. Harassment, discrimination and
publishing private data are not welcome.

## Security

Do not report vulnerabilities in a public issue. See `SECURITY.md`.
