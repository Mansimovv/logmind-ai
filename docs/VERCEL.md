# Deploying LogMind on Vercel

On Vercel the whole app is one serverless function (`app/asgi.py`). There is no worker and no
polling bot, so three things work differently from the Docker stack:

| Docker stack | Vercel |
| --- | --- |
| Bot process, long polling | Telegram calls `POST /telegram/webhook` |
| arq worker runs investigations | The API calls itself: `POST /internal/investigations/{id}/run` |
| Worker cron reaps stale runs every 5 min | Vercel Cron calls `GET /internal/cron` daily, and every run reaps first |

The mode switches on automatically: Vercel sets `VERCEL=1`.

## Limits to know first

- **Duration.** A function is killed after 300 s (Hobby). `INVESTIGATION_MAX_DURATION_SECONDS`
  is therefore capped at 180 s on Vercel (the agent may use up to 90 s more to write the
  report). Chat replies share the same cap. Long, wide-range investigations will stop early
  with a partial report.
- **AI provider.** `AI_PROVIDER=claude_code` is not available (the Claude Code CLI does not fit
  a serverless bundle). Use `anthropic` or `openai` with an API key.
- **PostgreSQL and Redis are external.** Any managed PostgreSQL (Neon, Supabase, ...) and any
  Redis reachable over TCP/TLS (Upstash: use the `rediss://` URL, not the REST URL).
- **Private Loki/Grafana.** Vercel functions run on the public internet; targets on a private
  network are unreachable.

## 1. Create the database and Redis

Create both, then run the migrations and create the first owner from your machine:

```bash
uv sync
export DATABASE_URL='postgresql://USER:PASSWORD@HOST/DB?sslmode=require'   # libpq URLs work as is
export REDIS_URL='rediss://default:PASSWORD@HOST:6379'
export CREDENTIALS_ENCRYPTION_KEYS="$(uv run logmind generate-key)"
export JWT_SECRET_KEY="$(openssl rand -hex 32)"

uv run alembic upgrade head
uv run logmind create-admin --org-name Acme --org-slug acme --email you@example.com --telegram-link
```

Keep the two generated secrets and the printed Telegram link code: the same values go into
Vercel in the next step. Use a direct (non-pooled) database host for the migration.

## 2. Create the Vercel project and set the environment variables

Import the repository in Vercel (framework preset: FastAPI; no build settings to change).
Add these variables for the Production environment:

| Variable | Value |
| --- | --- |
| `DATABASE_URL`, `REDIS_URL` | as above |
| `CREDENTIALS_ENCRYPTION_KEYS`, `JWT_SECRET_KEY` | the values generated above |
| `CRON_SECRET` | `openssl rand -hex 32` (protects `/internal/*`; Vercel Cron sends it itself) |
| `APP_ENV` | `production` |
| `TELEGRAM_BOT_TOKEN` | from @BotFather |
| `AI_PROVIDER` + `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` | your provider |
| `PUBLIC_BASE_URL` | optional, e.g. `https://logmind.example.com` when you use a custom domain |

Every other variable in `.env.example` is optional and behaves the same as in Docker.
Without `PUBLIC_BASE_URL` the app uses the project's production domain
(`VERCEL_PROJECT_PRODUCTION_URL`).

## 3. Deploy and register the Telegram webhook

Deploy (push to the production branch, or `vercel --prod`). Then call the maintenance endpoint
once; it registers the webhook and the bot commands, and is safe to repeat:

```bash
curl -H "Authorization: Bearer $CRON_SECRET" https://YOUR-DOMAIN/internal/cron
# {"reaped":0,"telegram_webhook":true}
curl https://YOUR-DOMAIN/health/ready
```

Send `/start <code>` to the bot, add a connection with `/connect`, and ask a question.

## Notes

- A bot token can have either a webhook or a polling consumer. Stop the Docker `bot` service
  for the same token before step 3; starting it again deletes the webhook.
- Self-invocation and the webhook use the production domain. If Deployment Protection covers
  that domain, the app cannot call itself; keep the production domain public.
- The daily cron needs no setup beyond `CRON_SECRET`; it is declared in `vercel.json`.
- New migrations are not applied by a deployment: run `uv run alembic upgrade head` against the
  production database before deploying code that needs them.
