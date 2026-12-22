# Configuration and testing

## Private environment

Create `backend/.env` locally or inject environment variables through your process manager. No working environment files are required in Git.

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | Defaults to a local SQLite file. For MySQL use a private `mysql+pymysql://...` connection string |
| `OPERATOR_API_TOKEN` | Development dashboard token |
| `OPERATOR_IDENTITIES` | Production JSON mapping operator names to a token and one of viewer, dispatcher or admin |
| `BOLNA_API_TOKEN`, `BOLNA_AGENT_ID`, `BOLNA_DISPATCH_AGENT_ID` | Provider authentication and agent selection |
| `BOLNA_WEBHOOK_SECRET` | Independent bearer secret for provider callbacks |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER` | Matching messaging account and sender |
| `LOCATION_TOKEN_SECRET`, `LOCATION_TOKEN_TTL_SECONDS` | GPS URL signing secret and expiry, default 300 seconds |
| `BASE_URL`, `CORS_ALLOWED_ORIGINS` | Public GPS URL base and allowed dashboard origins |
| `SAVIOR_RUNTIME_MODE`, `WEB_CONCURRENCY` | Use development locally and set worker count to one |

For a live integration, use an HTTPS backend URL. Route the intake lifecycle to `/api/transcript/complete`, intake facts to `/api/emergency`, and station responses to `/api/dispatch/ack`. Configure authentication in the provider dashboard. The [Bolna bundle](../bolna-agent/bundle.json) contains portable templates. Render placeholders privately and verify the hosted behavior with controlled test contacts. Shared numbers, provider trial restrictions, and carrier delivery can affect live results.

Seed the public station directory with `uv run python -m app.seed_stations` only when needed. Use a disposable database and controlled station numbers for demos with live calling enabled.

## Checks

Run from `backend`:

```text
uv run pytest tests -q --ignore=tests/test_mysql_integrity.py
uv run python tools/secret_scan.py
uv run python tools/python_quality.py
```

Run from `frontend`:

```text
npm run lint
npx tsc -b --noEmit
npx vitest run
npm run build
```

MySQL integration tests require a disposable MySQL database configured through `SAVIOR_TEST_MYSQL_URL`. Automated tests use scripted or mocked providers. The manually invoked call scripts can place real calls when supplied with live credentials. Verify SMS delivery, GPS submission, and persisted ACKs as separate signals.
