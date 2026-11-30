# Deploying LogMind on an Ubuntu VPS

The stack runs entirely in Docker Compose on one host:

- PostgreSQL
- Redis
- a one-shot migration job
- the API
- the worker
- the Telegram bot

The bot uses long polling, so **no inbound port is needed for Telegram**. Expose the REST API
only if you want to use it from outside the server.

## Requirements

- Ubuntu 22.04 or 24.04, at least 2 vCPU, 4 GB RAM and 20 GB disk.
- Outbound HTTPS to `api.telegram.org`, your AI provider (`api.anthropic.com` or
  `api.openai.com`) and your Grafana or Loki.
- A Telegram bot token from [@BotFather](https://t.me/BotFather).
- An Anthropic or OpenAI API key, or a Claude subscription token (see below).
- A Grafana service account with the **Viewer** role, or a Loki URL with read credentials.

## 1. Install Docker

Use Docker's official apt repository:

```bash
sudo apt-get update && sudo apt-get install -y ca-certificates curl git
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] \
https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

## 2. Firewall

```bash
sudo ufw allow OpenSSH
sudo ufw allow 80,443/tcp    # only if you will expose the REST API (step 7)
sudo ufw enable
```

Docker-published ports bypass ufw. That is why the compose file publishes nothing except the API,
and binds it to `127.0.0.1`. PostgreSQL and Redis are reachable only inside the compose network.

## 3. Get the code and configure it

```bash
sudo mkdir -p /opt/logmind && sudo chown "$USER" /opt/logmind
git clone <your-repository-url> /opt/logmind
cd /opt/logmind
cp .env.example .env && chmod 600 .env

# Generate the required secrets in place.
sed -i "s|^CREDENTIALS_ENCRYPTION_KEYS=.*|CREDENTIALS_ENCRYPTION_KEYS=k1:$(openssl rand -base64 32 | tr '+/' '-_')|" .env
sed -i "s|^JWT_SECRET_KEY=.*|JWT_SECRET_KEY=$(openssl rand -hex 32)|" .env
sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(openssl rand -hex 24)|" .env
```

Then edit `.env` and set:

- `TELEGRAM_BOT_TOKEN`
- `AI_PROVIDER` (`anthropic` or `openai`) and the matching `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`.
  To use a Claude subscription instead of an API key, set `AI_PROVIDER=claude_code` and put the
  token printed by `claude setup-token` (run it on any machine with Claude Code) into
  `CLAUDE_CODE_OAUTH_TOKEN`. Usage then counts against that subscription's limits, so this is
  meant for your own bot, not for a service shared with other people.
- `CHAT_TIMEZONE` (for example `Asia/Baku`) so times in chat are read and shown in your zone
- optionally `AI_MODEL`, the budgets, and the rate limits (every variable is documented inline)

If your Loki or Grafana is on a private network the server can reach (VPN, VPC, LAN), allow its
range with `OUTBOUND_ALLOWED_CIDRS=10.20.0.0/16`. By default the server refuses private,
loopback and link-local destinations (SSRF protection).

**Store `CREDENTIALS_ENCRYPTION_KEYS` in a password manager now.** Without it, the Grafana and
Loki credentials stored in the database cannot be decrypted. Keep it apart from database backups,
because a backup plus the key together reveal those credentials.

## 4. Start the stack

```bash
docker compose up -d --build
docker compose ps
```

`migrate` should show `Exited (0)`. `postgres`, `redis`, `api`, `worker` and `bot` should be
`healthy` after about 30 seconds. Logs are JSON with secrets redacted:

```bash
docker compose logs -f api worker bot
```

## 5. Create the first owner and link Telegram

```bash
docker compose exec api logmind create-admin \
  --org-name "Acme" --org-slug acme --email you@example.com --telegram-link
```

The command asks for a password (at least 12 characters). It prints a one-time code. Send
`/start <code>` to your bot within 15 minutes to link your Telegram account.

For more users:

1. Create them with `POST /api/v1/users` (owner or admin token).
2. Give them a link code:
   - `docker compose exec api logmind link-code --email them@example.com`, or
   - `POST /api/v1/users/{id}/telegram-link-code`.

Roles are `owner`, `admin` (manage), `member` (investigate) and `viewer` (read only).

## 6. Connect Grafana or Loki

In Telegram, run `/connect` (owner or admin):

1. Choose Grafana or Loki.
2. Send the URL.
3. Send the token. The bot deletes the message containing the token.

The bot then tests the connection and discovers Loki datasources and services.

With the API, use `POST /api/v1/projects/{id}/grafana-connections`, then `/test` and
`/discover-datasources`. For direct access use `POST /api/v1/projects/{id}/loki-connections`.
OpenAPI documentation is served at `/docs`.

Then ask a question in plain text, for example *"Why did checkout start failing around 14:00?"*

## 7. Expose the REST API with TLS (optional)

Install [Caddy](https://caddyserver.com/docs/install) on the host and put this in
`/etc/caddy/Caddyfile`:

```
logmind.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Then run `sudo systemctl reload caddy`. Caddy obtains and renews the certificate. nginx works the
same way: `proxy_pass http://127.0.0.1:8000` with
`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for`.

**Client IPs.** A proxy on the host reaches the container through the Docker gateway of the
compose network. That network's subnet is pinned by `LOGMIND_DOCKER_SUBNET` (default
`172.30.240.0/24`), and the API trusts `X-Forwarded-For` only from that subnet. The real client
IP is therefore used for login rate limiting and audit logs, and a client cannot spoof it by
sending its own header. If your proxy reaches the API from elsewhere, set `FORWARDED_ALLOW_IPS`
to its address. Never set it to `*`.

Consider `API_DOCS_ENABLED=false` on a public endpoint. If you don't expose the API at all, reach
it through an SSH tunnel: `ssh -L 8000:127.0.0.1:8000 your-vps`.

## 8. Backups

Only PostgreSQL holds durable data. Redis holds the job queue, rate-limit counters and Telegram
dialogue state, so it does not need backups.

```bash
# Daily dump (e.g. from cron); custom format, compressed.
docker compose exec -T postgres pg_dump -U logmind -Fc logmind > /var/backups/logmind-$(date +%F).dump

# Restore into a running stack (stop the writers first).
docker compose stop api worker bot
docker compose exec -T postgres pg_restore -U logmind -d logmind --clean --if-exists < logmind-YYYY-MM-DD.dump
docker compose start api worker bot
```

## 9. Upgrades

```bash
cd /opt/logmind && git pull
docker compose up -d --build
```

`migrate` runs before the API, worker and bot start. The worker gets 60 seconds to finish
running jobs. Any investigation it cannot finish is marked failed by the stale-job reaper,
never re-run silently, so there is no duplicate AI spend.

## 10. Rotating secrets

| Secret | How to rotate | Effect |
|---|---|---|
| `CREDENTIALS_ENCRYPTION_KEYS` | Prepend a new key: `k2:<new>,k1:<old>` | New and updated credentials use `k2`; existing ones still decrypt with `k1`. To retire `k1`, re-enter each connection's credentials, then remove `k1`. There is no bulk re-encryption command yet. |
| `JWT_SECRET_KEY` | Replace the value | All API tokens become invalid; users log in again |
| `TELEGRAM_BOT_TOKEN` | Revoke in @BotFather, then replace | None beyond the restart |
| AI provider keys | Replace the value | None beyond the restart |

After changing `.env`, run `docker compose up -d --force-recreate api worker bot`.

## 11. Monitoring and troubleshooting

- Point an external uptime check at `https://logmind.example.com/health/ready`. It returns 503
  when PostgreSQL or Redis is unavailable.
- Container health checks cover each role. The bot and worker check heartbeat keys in Redis, and
  Docker restarts unhealthy containers via `restart: unless-stopped`.
- **The bot does not answer.** Only one process may poll a bot token. Stop any other copy that
  uses the same token. The bot removes a leftover webhook at startup.
- **A connection test fails with a "private or reserved range" message.** The target resolves to
  a private address; allow it with `OUTBOUND_ALLOWED_CIDRS`.
- **Investigations fail immediately.** Check `docker compose logs worker`. The usual causes are
  a missing or invalid AI key, or a model name that does not exist. The report shows the stop
  reason.
- **Costs.** `GET /api/v1/usage` (owner or admin) breaks down tokens and estimated cost by model
  and project.
