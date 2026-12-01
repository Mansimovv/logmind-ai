# LogMind

LogMind is an AI investigation assistant for production problems. Connect your Grafana or Loki,
describe an issue to a Telegram bot in plain language, and an AI agent investigates the logs:

- It discovers services and labels.
- It writes and validates LogQL, then runs read-only queries.
- It groups and correlates errors, and compares the incident with a baseline.
- It answers with a report built only on evidence it can cite: confirmed observations, strong
  and weak hypotheses, unknowns, a confidence level, recommendations and a timeline of real log
  lines.

LogMind v1 is strictly **read-only**. The agent cannot change infrastructure, dashboards or data.
Credentials are encrypted at rest. Only redacted, truncated log excerpts are sent to the AI
provider.

- Architecture, security model, database design and roadmap: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Production deployment on an Ubuntu VPS: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)

## Features

- **Telegram bot** with these commands:

  | Command | Purpose |
  |---|---|
  | `/start` | link your account |
  | `/help` | how to use LogMind |
  | `/projects` | choose the active project |
  | `/connections` | list Grafana/Loki connections |
  | `/connect` | add a connection (admins) |
  | `/status` | connection health and running work |
  | `/errors` | quick error scan, no AI |
  | `/analyze` | full investigation with a structured, evidence-validated report |
  | `/history` | recent investigations |
  | `/settings` | account and AI settings |
  | `/cancel` | cancel the current action |

  Any other text is a chat: the assistant answers directly and queries the active project's
  logs when the question needs them (naming a project in the message makes it active).
  Progress updates live in the chat.
- **REST API** (`/api/v1`, OpenAPI at `/docs`): auth, users, projects, Grafana/Loki connections
  (test and discovery), investigations (start, status, steps, report, cancel), AI configuration,
  usage and cost, audit log.
- **AI providers:** Anthropic (default `claude-opus-5-5`), OpenAI, and `claude_code` (a Claude
  subscription through the Claude Agent SDK, no API key), behind one interface. All
  support tool calling and structured report output, track tokens, cache usage and cost, and
  enforce retries, timeouts and per-investigation budgets.
- **Grafana and Loki:** direct Loki, or Loki through the Grafana datasource proxy. Grafana uses a
  service-account token, and a Viewer role is enough. Multiple instances per project are
  supported, with datasource and service discovery, connection tests, and SSRF protection.
- **Multi-tenant:** organizations, projects and roles (owner, admin, member, viewer), audit
  logging, and rate limits.

## Quick start (Docker)

```bash
cp .env.example .env && chmod 600 .env
# Fill in CREDENTIALS_ENCRYPTION_KEYS, JWT_SECRET_KEY, POSTGRES_PASSWORD, TELEGRAM_BOT_TOKEN and
# an AI key (see the comments in .env.example, or docs/DEPLOYMENT.md step 3).
docker compose up -d --build
docker compose exec api logmind create-admin --org-name Acme --org-slug acme \
  --email you@example.com --telegram-link
```

Send `/start <code>` to your bot, add a connection with `/connect`, and ask a question.

To run everything on Vercel instead (webhook bot, no worker), see
[docs/VERCEL.md](docs/VERCEL.md).

## Local development

Requirements: Python 3.12+, [uv](https://docs.astral.sh/uv/) and Docker (for PostgreSQL and
Redis).

```bash
uv sync --extra claude-code
docker run -d --name logmind-pg -e POSTGRES_USER=logmind -e POSTGRES_PASSWORD=dev \
  -e POSTGRES_DB=logmind -p 127.0.0.1:5432:5432 postgres:17.6-alpine
docker run -d --name logmind-redis -p 127.0.0.1:6379:6379 redis:7.4-alpine

cp .env.example .env
# Set the required secrets (uv run logmind generate-key prints an encryption key entry) plus:
#   DATABASE_URL=postgresql+asyncpg://logmind:dev@localhost:5432/logmind
#   REDIS_URL=redis://localhost:6379/0
#   APP_ENV=development
#   LOG_JSON=false

uv run alembic upgrade head
uv run uvicorn app.main:app_factory --factory --reload   # API on :8000
uv run arq app.workers.main.WorkerSettings              # worker
uv run python -m app.telegram.bot                       # bot (needs TELEGRAM_BOT_TOKEN)
```

For a Loki or Grafana on `localhost` during development, set
`OUTBOUND_ALLOW_PRIVATE_NETWORKS=true` and, for plain HTTP, `OUTBOUND_ALLOW_HTTP=true`.

## Tests and checks

The tests need no real Grafana, Loki, Telegram or AI provider:

- Loki is replaced by an in-process fake that evaluates the LogQL subset the tools generate.
- AI providers are exercised through their real SDKs against a mocked HTTP transport.
- The agent is driven by scripted model turns.

```bash
uv run pytest                     # SQLite + in-memory Redis fake
TEST_DATABASE_URL=postgresql+asyncpg://logmind:dev@localhost:5432/logmind_test uv run pytest
uv run ruff format --check app tests && uv run ruff check app tests
uv run mypy app                   # strict
uv run alembic check              # models and migrations in sync
```

The `TEST_DATABASE_URL` run needs a dedicated, existing database. Its tables are dropped and
recreated for every test.
