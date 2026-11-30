# LogMind architecture

LogMind lets a developer describe a production problem in Telegram (or through the REST API)
and has an AI agent investigate the project's Grafana Loki logs, read-only, and answer with an
evidence-backed report.

## 1. Request flow

```
Telegram user ──► bot (aiogram, long polling) ──┐
REST client ────► api (FastAPI) ────────────────┤  create Investigation row (status=queued)
                                                ▼
                                   Redis (arq queue) ──► worker (arq)
                                                            │ InvestigationRunner
                                                            │   InvestigationAgent loop
                                                            │     LLM provider (Anthropic / OpenAI)
                                                            │     ToolRegistry ──► LogQL validator
                                                            │                    ──► Loki / Grafana (GET only)
                                                            ▼
                                   PostgreSQL: steps, evidence, report, usage, audit
                                                            │
                         Telegram progress edits + final report ◄┘
```

1. The question arrives as a Telegram message or `POST /api/v1/projects/{id}/investigations`.
2. `InvestigationService.create` checks role, project, Loki connection, AI provider
   configuration, time-window limits, per-user hourly quota and per-organization concurrency.
   It commits the row and then enqueues the job. The job id is `investigation:{id}`, so enqueueing
   is idempotent.
3. The worker claims the investigation atomically (`UPDATE ... WHERE status='queued'`). It
   resolves the effective AI configuration and runs the agent loop.
4. Each LLM turn and each tool call is stored as an `investigation_steps` row in its own
   transaction, so a crash still leaves an audit trail. Telegram gets a throttled progress edit.
5. The report is validated against the evidence store. If the model fails, a deterministic
   fallback report is built from the collected evidence instead. The report, cited evidence,
   usage and cost are then stored.

## 2. Processes

One image runs four roles, each chosen by the compose `command`:

| Role | Command | Responsibility |
|---|---|---|
| `migrate` | `alembic upgrade head` | One-shot schema migration before the others start |
| `api` | `uvicorn app.main:app_factory --factory` | REST API, OpenAPI docs, `/health/live`, `/health/ready` |
| `worker` | `arq app.workers.main.WorkerSettings` | Runs investigations; a cron job every 5 min marks stuck ones failed |
| `bot` | `python -m app.telegram.bot` | Telegram long polling. No inbound port is needed |

All four are stateless. State lives in PostgreSQL (durable) and Redis (queue, rate limits,
cancel flags, Telegram FSM state). The API and worker can be scaled horizontally. The bot must
stay a single instance, because Telegram allows only one long-polling consumer per token.

## 3. Code layout

```
app/
  core/          config (pydantic-settings), crypto (AES-GCM), security (argon2, JWT), redaction,
                 logging, rate limiting, runtime (engine/session factory/redis), errors
  models/        SQLAlchemy 2 models (one file per aggregate) + enums
  schemas/       Pydantic v2 request/response models
  repositories/  database access, always scoped by organization
  services/      business rules and authorization (Actor: who is acting, with which role)
  integrations/  outbound HTTP (SSRF guard), Grafana client, Loki client, LogQL validator
  ai/
    providers/   provider-neutral conversation interface; Anthropic + OpenAI adapters, pricing
    tools/       the 10 investigation tools, registry, per-investigation ToolContext
    prompts/     static system prompt + per-investigation briefing
    agents/      InvestigationAgent: the tool loop with budgets
  investigations/ log processing (grouping, signatures), evidence store, report validation,
                 runner (persistence around the agent)
  api/           FastAPI routes, dependencies, error handlers, middleware
  telegram/      bot handlers (thin), TelegramBotService (logic), formatting, progress sink
  workers/       arq queue adapter and worker entry point
  cli.py         `logmind` admin CLI (generate-key, create-admin, link-code, healthcheck)
migrations/      Alembic (async), revision 0001 = full schema
tests/           unit, integration (fake Loki, fake LLM), api (HTTP-level)
```

Routes and Telegram handlers only parse input and render output. Rules live in services, and
SQL lives in repositories.

## 4. The investigation agent

### Provider abstraction

`LLMProvider.start_conversation(system, tools, response_schema, settings)` returns an
`LLMConversation` that keeps the provider-native message history. The agent only sees the
following neutral types:

- `AssistantTurn`: the model's text, its tool calls, the stop reason and token usage.
- `ToolCall`: one requested tool invocation.
- `ToolResultMessage`: the result sent back to the model.

| | Anthropic | OpenAI |
|---|---|---|
| Tools | `tools` + `tool_choice` auto, or none on the final turn | function tools |
| Final report | `output_config.format` JSON schema | `response_format` strict JSON schema |
| Reasoning | `output_config.effort` | `reasoning_effort` |
| Caching | `cache_control` on the stable prefix (system + tools) | automatic prefix caching |
| Refusals | server-side fallback model (beta), `refusal` stop reason | `refusal` field |

A third provider, `claude_code`, runs the model through the Claude Agent SDK with a Claude
subscription token (`CLAUDE_CODE_OAUTH_TOKEN`). The SDK owns the model loop in a Claude Code
subprocess and reaches the tools through an in-process MCP server, so the adapter inverts
control: a turn ends when tool calls appear in the message stream, and the MCP handlers wait
for the results the agent passes to `add_tool_results`. The agent therefore keeps its budgets,
argument validation and evidence store. The subprocess has no built-in tools and loads no
settings; "no tools on the final turn" cannot be enforced there, so late calls are rejected by
the agent instead.

Token usage, including cache reads and writes, is recorded per turn. Cost is estimated from a
price table with optional `AI_PRICING_OVERRIDES`. An unknown model gets cost `null`, never a
guess.

### Loop and budgets

The loop is append-only: model turn → validate and run the tool calls → feed back the results.
It continues until the model answers without tool calls. Hard limits come from `.env`, and an
organization or project can only lower them:

- tool calls
- LLM turns
- wall-clock duration (soft stop at 80%)
- total tokens (soft stop at 90%)
- context size (soft stop at 85%)

At a soft limit the agent gets a notice and must write the report on its next turn, with tools
disabled. If the report fails schema validation, the agent gets one repair attempt. Cancellation
is a Redis flag that is checked between steps.

### Tools (all read-only)

| Tool | Purpose |
|---|---|
| `discover_services` | services in the window with log volume and error-like volume |
| `discover_labels` | label names, or the values of one label |
| `search_logs` | keyword or service search without LogQL |
| `query_logql` | validated arbitrary LogQL (log or metric) |
| `filter_errors` | error-like lines grouped into patterns |
| `analyze_errors` | per-service error counts, ratio, peak, spike start, trend |
| `compare_logs` | incident window vs baseline: totals, new, persisting and gone patterns |
| `correlate_errors` | follow a trace or request id across services, or find errors close in time |
| `get_log_context` | lines before and after one evidence entry in the same stream |
| `get_connection_health` | reachability of the project's Loki connections |

Tool arguments are Pydantic models with `extra="forbid"`. Every query passes `validate_logql`,
which requires:

- a non-empty stream selector
- at most 8 selectors, and no subqueries
- bounded range vectors and offsets
- a length cap, no control characters and no Grafana template variables
- clamped time ranges (max range and max lookback come from settings)

LogQL has no write operations, and both clients only issue `GET` requests, so read-only holds
by construction.

A rejected query goes back to the model as a correctable error. A transient upstream error is
returned with a "(transient…)" hint. Results are cut to `INVESTIGATION_TOOL_RESULT_MAX_CHARS`
while keeping the JSON valid.

### Evidence and the report

Every log line a tool returns is redacted (secrets, tokens, credentials and optionally e-mail
addresses) and truncated, then stored in an in-memory `EvidenceStore` under a reference such as
`E12`. Only these redacted excerpts, plus aggregates, reach the model, never raw Loki responses.

The report schema (`ReportDraft`) has these fields:

- summary
- `evidence_sufficient`
- confidence
- affected services
- observations, each with `evidence_refs`
- hypotheses, strong or weak, with reasoning and refs
- unknowns
- recommendations, with priority

`validate_report` enforces the evidence rules:

- Unknown refs are dropped.
- An observation without valid refs becomes an unknown.
- A strong hypothesis without refs is downgraded to weak.
- Confidence is capped when evidence is thin.

The timeline shown to users is built from the stored evidence (real timestamps and lines), never
from model text. Only cited evidence is persisted in `log_evidence`.

## 5. Connecting Grafana and Loki

Two connection modes for Loki:

| Mode | URL used | Auth | When to use |
|---|---|---|---|
| `direct` | `https://loki.example.com/loki/api/v1/...` | none, bearer token, or basic; optional `X-Scope-OrgID` tenant | Loki is reachable from the server |
| `grafana_proxy` | `https://grafana.example.com/api/datasources/proxy/uid/<uid>/loki/api/v1/...` | the Grafana service-account token | Loki is only reachable through Grafana (Grafana Cloud, private Loki) |

Grafana setup:

1. In Grafana, create a service account with the **Viewer** role and a token.
2. Add the Grafana connection (Telegram `/connect`, or `POST /projects/{id}/grafana-connections`).
3. Test it. The test checks reachability (`/api/health`), authentication (`/api/org`) and
   datasource access.
4. Discover datasources. If a least-privilege account gets 403 on `/api/datasources`, the client
   falls back to `/api/frontend/settings`, which lists the datasources the account can query.
   Discovery stores each datasource and creates a `grafana_proxy` Loki connection per Loki
   datasource.

A Loki connection test checks:

- label access
- a 1-line query over the last 15 minutes
- the Loki version

Service discovery picks the service label (`service_name`, `service`, `app`, … `job`) and
stores the services it finds.

Every outbound request goes through the SSRF guard:

- `https` only, unless `OUTBOUND_ALLOW_HTTP=true`.
- DNS is resolved once, and private, loopback and link-local addresses are rejected unless
  `OUTBOUND_ALLOW_PRIVATE_NETWORKS=true` or the address is inside `OUTBOUND_ALLOWED_CIDRS`.
- The connection is pinned to the vetted IP while keeping the original Host header and TLS SNI.
  This defeats DNS rebinding.
- Redirects are not followed, and responses are capped at `HTTP_MAX_RESPONSE_BYTES`.

## 6. Security model

- **Credentials at rest.** Grafana and Loki secrets use AES-256-GCM in a separate
  `connection_secrets` table. The associated data binds each ciphertext to its owner row, so a
  ciphertext copied to another row will not decrypt. `CREDENTIALS_ENCRYPTION_KEYS` supports
  rotation: the first key encrypts and all keys decrypt.
- **No credential echo.** API responses expose only `has_credentials`. The Telegram `/connect`
  flow deletes the message that contained the token. AI provider keys exist only in the server
  environment.
- **Logging.** Structured JSON logs pass a redaction filter that removes tokens, passwords,
  Authorization headers and key-like values. Request and response bodies are not logged.
- **Authentication.** Passwords use argon2id. Logins use a timing-equalised check for unknown
  users. Access tokens are JWTs (HS256) with audience and expiry checks. Telegram accounts are
  linked with one-time codes (`/start <code>`).
- **Authorization.** The tenant is an organization. Roles are owner/admin (manage connections,
  users, AI config), member (investigate) and viewer (read). Checks run in the services, and
  every repository query is scoped by organization.
- **Abuse limits.** Redis fixed-window limits cover:
  - API requests per user
  - logins per IP
  - Telegram messages per user
  - investigations per user per hour
  - concurrent investigations per organization
- **Prompt injection.** The system prompt marks log content as untrusted data. The model has no
  write-capable tool, so the worst case is a misleading report, which the evidence validation
  limits.

## 7. Database design

PostgreSQL 17 (SQLite is used only for fast local tests). All ids are UUIDs and all timestamps
are `timestamptz`. Deleting an organization or project cascades to its rows. Users and audit
history are kept with `SET NULL`.

| Table | Purpose | Key constraints |
|---|---|---|
| `organizations` | tenant | unique `slug` |
| `users` | members of one organization; role, argon2 hash | unique `email` |
| `telegram_accounts` | Telegram user ↔ LogMind user, selected project | unique `telegram_user_id` |
| `projects` | a system under investigation (name, stack, description) | unique (`organization_id`, `slug`) |
| `grafana_connections` | Grafana base URL, auth method, status, version | unique (`project_id`, `name`) |
| `datasources` | discovered Grafana datasources | unique (`grafana_connection_id`, `uid`) |
| `loki_connections` | direct or grafana_proxy Loki access, service label, status | unique (`project_id`, `name`); one default per project (partial unique index) |
| `connection_secrets` | encrypted credentials, one row per Grafana or Loki connection | unique FK to each owner |
| `services` | discovered service label values | unique (`loki_connection_id`, `label_name`, `label_value`) |
| `ai_provider_configs` | provider, model, effort and budget overrides per organization or project | partial unique indexes: one org default, one per project |
| `investigations` | question, window, status, stop reason, provider/model, token and cost totals | indexes (`project_id`, `created_at`), (`organization_id`, `status`) |
| `investigation_steps` | each LLM turn and tool call: input, summary, status, duration, tokens | unique (`investigation_id`, `sequence`) |
| `log_evidence` | cited, redacted log lines (ref, timestamp, labels, service, level) | unique (`investigation_id`, `ref`) |
| `investigation_reports` | validated report (summary, confidence, JSON content), origin agent or fallback | unique `investigation_id` |
| `usage_records` | per-investigation token and cost accounting | index (`organization_id`, `created_at`) |
| `audit_logs` | security-relevant actions (logins, connection and user changes, investigations) | indexes on (org, time), resource, action |

## 8. Configuration

All configuration is read from the environment, normally through `.env`. `.env.example`
documents every variable. The required ones are:

| Variable | Purpose |
|---|---|
| `CREDENTIALS_ENCRYPTION_KEYS` | `keyid:base64key[,old...]`: AES-256 keys for stored credentials |
| `JWT_SECRET_KEY` | ≥ 32 random characters, signs API tokens |
| `POSTGRES_PASSWORD` | database password (compose builds `DATABASE_URL` from it) |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` | the credential for `AI_PROVIDER` |
| `TELEGRAM_BOT_TOKEN` | required for the bot and for progress or report delivery |

Groups of optional settings:

- **AI model:** `AI_MODEL`, `AI_REASONING_EFFORT`, `AI_PRICING_OVERRIDES`.
- **Investigation budgets:** the `INVESTIGATION_*` variables.
- **Loki guard rails:** the `LOKI_*` variables.
- **Outbound policy:** `OUTBOUND_*` and `HTTP_*`.
- **Rate limits:** the `RATE_LIMIT_*` variables.
- **API:** `API_*`, `FORWARDED_ALLOW_IPS`.

Blank values mean "not set".

## 9. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Model invents causes or log lines | evidence refs required; validation drops or downgrades unsupported claims; timeline comes from stored evidence; fallback report on failure |
| Expensive or runaway queries | LogQL validator, clamped ranges and limits, entry and series caps, per-investigation budgets, per-org concurrency |
| Runaway AI cost | token and turn budgets, per-user hourly quota, usage records and cost estimates (`/usage`) |
| Credential leakage | encryption at rest, write-only credential fields, log redaction, token message deletion in Telegram |
| SSRF through user-supplied URLs | the guarded transport (https, IP vetting, pinning, no redirects, size cap) |
| Prompt injection through log content | read-only toolset, untrusted-data instruction, evidence validation |
| Sensitive data sent to the AI provider | only redacted, truncated excerpts and aggregates are sent; e-mail redaction on by default. Log content still leaves your infrastructure, so choose the provider accordingly |
| Worker crash mid-investigation | per-step persistence, a stale-investigation reaper, `max_tries=1` (no duplicate AI spend) |
| Loki label conventions vary | service-label discovery over common candidates, plus `discover_labels` for the model |
| Provider API drift | adapters isolated behind `LLMProvider`; contract tests against SDK request shapes |

## 10. Roadmap

**Phase 1, implemented.** Everything above:

- multi-tenant model, auth and roles
- encrypted connections, Grafana/Loki clients with discovery and tests
- the 10 tools and the agent with budgets, evidence-validated reports and fallback
- Anthropic and OpenAI providers, usage and cost tracking
- REST API with OpenAPI
- the Telegram bot with all commands and live progress
- worker, Docker, compose, tests

**Phase 2, hardening and operations.**

- Prometheus metrics endpoint (investigation latency, tool errors, token spend) and alert rules.
- Refresh tokens or SSO for the API; per-organization data-retention jobs for evidence and steps.
- A `logmind reencrypt-secrets` command, so an old encryption key can be retired without
  re-entering every connection's credentials.
- Streaming LLM responses for faster Telegram progress on long turns.
- Replay and evaluation harness: rerun stored investigations against new prompts and models.

**Phase 3, depth.**

- Additional signal sources behind the same tool interface (Prometheus metrics, Tempo traces).
- Incident memory: link similar past investigations by error signatures.
- Scheduled checks ("tell me when checkout errors spike") built on the existing tools.

**Not planned for v1.** Any write action (restart, deploy, dashboard change, shell, SQL). The
product is read-only by design.
