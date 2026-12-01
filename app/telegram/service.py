"""Telegram bot behaviour, independent of aiogram so it can be tested directly. Handlers only
translate updates into these calls and send the returned replies."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html import escape
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.chat import ChatAgent
from app.ai.prompts.chat import build_chat_briefing
from app.ai.providers.base import GenerationSettings, ImageInput, ToolCall
from app.ai.providers.factory import ProviderNotConfiguredError, create_provider
from app.ai.providers.pricing import PricingTable
from app.ai.tools.context import ToolContext
from app.ai.tools.log_tools import TOOLS
from app.ai.tools.registry import ToolRegistry
from app.core.errors import NotFoundError, ValidationFailedError
from app.core.runtime import Runtime
from app.integrations.factory import ConnectionClientFactory
from app.investigations.evidence import EvidenceStore
from app.investigations.runner import TOOL_STAGES, ProviderFactory, query_limits
from app.models import Investigation, Project, TelegramAccount, UsageRecord
from app.models.enums import InvestigationSource, InvestigationStatus
from app.schemas.connections import GrafanaConnectionCreate, LokiConnectionCreate
from app.schemas.investigations import InvestigationCreate
from app.services.actor import Actor
from app.services.ai_config import resolve_effective_config
from app.services.connections import ConnectionService
from app.services.investigations import InvestigationQueue, InvestigationService
from app.services.projects import ProjectService
from app.services.users import TelegramLinkService
from app.telegram.formatting import (
    format_error_patterns,
    format_failure,
    format_report,
    format_status_line,
    split_message,
)

PENDING_QUESTION_KEY = "logmind:tg:pending:{user}"
CHAT_HISTORY_KEY = "logmind:tg:chat:{user}"
CHAT_BUSY_KEY = "logmind:tg:chat:busy:{user}"
_CHAT_HISTORY_MESSAGES = 12
_CHAT_HISTORY_CHARS = 2000
_CHAT_HISTORY_TTL_SECONDS = 2 * 3600
_PENDING_TTL_SECONDS = 600
_MAX_ERROR_MINUTES = 24 * 60
_HISTORY_SIZE = 10

HELP_TEXT = (
    "<b>LogMind</b> investigates your Grafana Loki logs with AI. It is strictly read-only.\n\n"
    "Just write to it: ask a question or describe a problem, e.g. <i>Users get 502 on checkout "
    "in shop since 14:00, find out why</i>. LogMind searches the logs and answers in the chat; "
    "naming a project makes it the active one.\n\n"
    "/projects – choose the active project\n"
    "/connections – Grafana/Loki connections of the project\n"
    "/connect – add a Grafana or Loki connection (admins)\n"
    "/status – connection health and running investigations\n"
    "/errors [minutes] – quick error scan without AI (default 60)\n"
    "/analyze &lt;question&gt; – full investigation with a structured report\n"
    "/history – your recent investigations\n"
    "/settings – your account and AI settings\n"
    "/cancel – cancel the current action or running investigation\n"
    "/help – this message"
)


@dataclass
class Reply:
    text: str
    # Rows of (label, callback data).
    buttons: list[list[tuple[str, str]]] = field(default_factory=list)


@dataclass
class StartedInvestigation:
    investigation: Investigation
    project: Project


class TelegramBotService:
    def __init__(
        self,
        session: AsyncSession,
        runtime: Runtime,
        queue: InvestigationQueue,
        clients: ConnectionClientFactory | None = None,
        provider_factory: ProviderFactory = create_provider,
    ) -> None:
        self._session = session
        self._runtime = runtime
        self._settings = runtime.settings
        self._queue = queue
        self._clients = clients or ConnectionClientFactory(
            runtime.settings, runtime.outbound_policy, runtime.secret_box
        )
        self._provider_factory = provider_factory

    # --- account linking ---------------------------------------------------------------------
    async def link(
        self, code: str, *, telegram_user_id: int, chat_id: int, username: str | None
    ) -> Reply:
        links = TelegramLinkService(self._session, self._runtime.redis, self._settings)
        user = await links.consume_code(
            code, telegram_user_id=telegram_user_id, chat_id=chat_id, username=username
        )
        return Reply(f"Linked to LogMind as <b>{escape(user.display_name)}</b>.\n\n{HELP_TEXT}")

    @staticmethod
    def unlinked() -> Reply:
        return Reply(
            "This Telegram account is not linked to LogMind yet.\n"
            "Ask an administrator for a link code (or create one via the API) and send "
            "<code>/start CODE</code>."
        )

    # --- projects ------------------------------------------------------------------------------
    async def _selected_project(self, actor: Actor, account: TelegramAccount) -> Project | None:
        projects = ProjectService(self._session, actor)
        if account.selected_project_id:
            try:
                return await projects.get(account.selected_project_id)
            except NotFoundError:
                account.selected_project_id = None
        all_projects = await projects.list_all()
        return all_projects[0] if len(all_projects) == 1 else None

    async def projects(self, actor: Actor, account: TelegramAccount) -> Reply:
        projects = await ProjectService(self._session, actor).list_all()
        if not projects:
            return Reply(
                "Your organization has no projects yet. An administrator can create one via"
                " the API."
            )
        selected = await self._selected_project(actor, account)
        lines = ["<b>Projects</b>"]
        buttons = []
        for project in projects:
            marker = " (active)" if selected and selected.id == project.id else ""
            lines.append(f"• {escape(project.name)} <code>{escape(project.slug)}</code>{marker}")
            buttons.append([(project.name[:40], f"project:{project.id}")])
        return Reply("\n".join([*lines, "", "Choose the active project:"]), buttons)

    async def select_project(
        self, actor: Actor, account: TelegramAccount, project_id: UUID
    ) -> Reply:
        project = await ProjectService(self._session, actor).get(project_id)
        account.selected_project_id = project.id
        return Reply(f"Active project: <b>{escape(project.name)}</b>")

    async def _require_project(self, actor: Actor, account: TelegramAccount) -> Project:
        project = await self._selected_project(actor, account)
        if project is None:
            raise ValidationFailedError("Choose a project first with /projects.")
        return project

    # --- connections & status -------------------------------------------------------------------
    def _connections(self, actor: Actor) -> ConnectionService:
        return ConnectionService(
            self._session,
            actor,
            settings=self._settings,
            secret_box=self._runtime.secret_box,
            policy=self._runtime.outbound_policy,
            clients=self._clients,
        )

    async def connections(self, actor: Actor, account: TelegramAccount) -> Reply:
        project = await self._require_project(actor, account)
        service = self._connections(actor)
        grafana = await service.list_grafana(project.id)
        loki = await service.list_loki(project.id)
        lines = [f"<b>Connections · {escape(project.name)}</b>"]
        for g in grafana:
            lines.append(
                f"• Grafana <b>{escape(g.name)}</b> {escape(g.base_url)} – {g.status.value}"
            )
        for c in loki:
            target = c.base_url or f"via Grafana datasource {c.datasource_uid}"
            default = " (default)" if c.is_default else ""
            lines.append(
                f"• Loki <b>{escape(c.name)}</b>{default} {escape(target)} – {c.status.value}"
            )
        if not grafana and not loki:
            lines.append("No connections yet. Admins can add one with /connect.")
        return Reply("\n".join(lines))

    async def status(self, actor: Actor, account: TelegramAccount) -> Reply:
        project = await self._require_project(actor, account)
        service = self._connections(actor)
        lines = [f"<b>Status · {escape(project.name)}</b>"]
        for connection in await service.list_loki(project.id):
            result = await service.test_loki(connection.id)
            failed = [c for c in result.checks if not c.ok]
            detail = f" – {escape(failed[0].detail[:150])}" if failed else ""
            lines.append(f"• Loki {escape(connection.name)}: <b>{result.status.value}</b>{detail}")
        recent = await InvestigationService(
            self._session,
            actor,
            settings=self._settings,
            redis=self._runtime.redis,
            rate_limiter=self._runtime.rate_limiter,
            queue=self._queue,
        ).list_recent_for_user(limit=_HISTORY_SIZE)
        active = [i for i in recent if i.status.is_active]
        lines.append(f"Your running investigations: {len(active)}")
        config = await resolve_effective_config(
            self._session,
            self._settings,
            organization_id=actor.organization_id,
            project_id=project.id,
        )
        lines.append(f"AI model: {escape(config.provider.value)} / {escape(config.model)}")
        return Reply("\n".join(lines))

    async def connect(
        self, actor: Actor, account: TelegramAccount, *, kind: str, url: str, token: str | None
    ) -> Reply:
        """Create a connection from the /connect conversation, then test and discover it."""
        actor.require_manage()
        project = await self._require_project(actor, account)
        service = self._connections(actor)
        host = urlsplit(url.strip()).hostname or "connection"
        lines: list[str] = []
        if kind == "grafana":
            if not token:
                raise ValidationFailedError("A Grafana service account token is required.")
            grafana = await service.create_grafana(
                project.id,
                GrafanaConnectionCreate(
                    name=f"grafana-{host}"[:120], base_url=url.strip(), token=token
                ),
            )
            result = await service.test_grafana(grafana.id)
            lines.append(f"Grafana <b>{escape(grafana.name)}</b>: {result.status.value}")
            if result.status.value == "healthy":
                discovery = await service.discover_datasources(
                    grafana.id, create_loki_connections=True
                )
                created = ", ".join(c.name for c in discovery.created_loki_connections) or "none"
                lines.append(f"Loki datasources added: {escape(created)}")
            else:
                lines += [
                    f"• {escape(c.name)}: {escape(c.detail[:200])}"
                    for c in result.checks
                    if not c.ok
                ]
        else:
            loki = await service.create_loki(
                project.id,
                LokiConnectionCreate(
                    name=f"loki-{host}"[:120],
                    mode="direct",
                    base_url=url.strip(),
                    auth_method="bearer" if token else "none",
                    token=token,
                ),
            )
            result = await service.test_loki(loki.id)
            lines.append(f"Loki <b>{escape(loki.name)}</b>: {result.status.value}")
            lines += [
                f"• {escape(c.name)}: {escape(c.detail[:200])}" for c in result.checks if not c.ok
            ]
            if result.status.value == "healthy":
                label, services = await service.discover_services(loki.id)
                if label:
                    lines.append(
                        f"Discovered {len(services)} services via label"
                        f" <code>{escape(label)}</code>."
                    )
        return Reply("\n".join(lines))

    # --- quick error scan (no AI) -----------------------------------------------------------------
    async def errors(self, actor: Actor, account: TelegramAccount, minutes: int) -> Reply:
        project = await self._require_project(actor, account)
        minutes = max(
            1, min(minutes, _MAX_ERROR_MINUTES, self._settings.loki_max_query_range_hours * 60)
        )
        connections = await self._connections(actor).list_loki(project.id)
        if not connections:
            raise ValidationFailedError("This project has no Loki connection yet.")
        now = datetime.now(UTC)
        context = ToolContext(
            connections=connections,
            client_provider=self._clients.loki,
            evidence=EvidenceStore(self._runtime.redactor),
            limits=query_limits(self._settings),
            default_limit=self._settings.loki_default_entries_limit,
            max_series=self._settings.loki_max_series,
            window=(now - timedelta(minutes=minutes), now),
        )
        registry = ToolRegistry(
            TOOLS, max_result_chars=self._settings.investigation_tool_result_max_chars
        )
        try:
            execution = await registry.execute(
                ToolCall(id="scan", name="filter_errors", arguments={}), context
            )
        finally:
            await context.aclose()
        if execution.is_error:
            return Reply(f"The error scan failed: {escape(execution.error or 'unknown error')}")
        return Reply(format_error_patterns(project.name, minutes, json.loads(execution.content)))

    # --- chat (free text) -------------------------------------------------------------------------
    async def chat(
        self,
        actor: Actor,
        account: TelegramAccount,
        message: str,
        *,
        on_stage: Callable[[str], Awaitable[None]],
        images: Sequence[ImageInput] = (),
    ) -> Reply:
        """Answer a free-text message (optionally with images), querying the active project's
        logs when needed. The reply text is model-written Telegram HTML; senders must fall back
        to plain text."""
        busy_key = CHAT_BUSY_KEY.format(user=account.telegram_user_id)
        busy_ttl = self._settings.investigation_max_duration_seconds + 120
        if not await self._runtime.redis.set(busy_key, "1", nx=True, ex=busy_ttl):
            return Reply("I am still working on your previous message; please wait for it.")
        try:
            return await self._chat(actor, account, message, on_stage, images)
        finally:
            await self._runtime.redis.delete(busy_key)

    async def _chat(
        self,
        actor: Actor,
        account: TelegramAccount,
        message: str,
        on_stage: Callable[[str], Awaitable[None]],
        images: Sequence[ImageInput],
    ) -> Reply:
        projects = ProjectService(self._session, actor)
        named = await projects.match_in_text(message, prefix=True)
        if len(named) == 1:  # naming a project in the message makes it the active one
            account.selected_project_id = named[0].id
        project = named[0] if len(named) == 1 else await self._selected_project(actor, account)
        service = self._connections(actor)
        connections = await service.list_loki(project.id) if project else []
        services = await service.list_services(project.id) if project and connections else []
        config = await resolve_effective_config(
            self._session,
            self._settings,
            organization_id=actor.organization_id,
            project_id=project.id if project else None,
        )
        try:
            provider = self._provider_factory(self._settings, config.provider)
        except ProviderNotConfiguredError as exc:
            return Reply(escape(str(exc)))

        history_key = CHAT_HISTORY_KEY.format(user=account.telegram_user_id)
        history: list[list[str]] = json.loads(await self._runtime.redis.get(history_key) or "[]")
        now = datetime.now(UTC)
        window = (
            now - timedelta(minutes=self._settings.investigation_default_lookback_minutes),
            now,
        )
        context = (
            ToolContext(
                connections=connections,
                client_provider=self._clients.loki,
                evidence=EvidenceStore(self._runtime.redactor),
                limits=query_limits(self._settings),
                default_limit=self._settings.loki_default_entries_limit,
                max_series=self._settings.loki_max_series,
                window=window,
            )
            if connections
            else None
        )
        agent = ChatAgent(
            provider,
            GenerationSettings(
                model=config.model,
                max_output_tokens=self._settings.ai_max_output_tokens,
                reasoning_effort=config.reasoning_effort,
            ),
            ToolRegistry(
                TOOLS if connections else [],
                max_result_chars=self._settings.investigation_tool_result_max_chars,
            ),
            max_tool_calls=config.max_tool_calls,
            max_duration_seconds=config.max_duration_seconds,
            on_tool=lambda execution: on_stage(
                TOOL_STAGES.get(execution.call.name, "Investigating")
            ),
        )
        briefing = build_chat_briefing(
            message=message,
            history=[(role, text) for role, text in history],
            project=project,
            project_names=[p.name for p in await projects.list_all()],
            connections=connections,
            known_services=sorted({s.label_value for s in services}),
            window=window,
            now=now,
            timezone=self._settings.chat_timezone,
            max_tool_calls=config.max_tool_calls,
            max_range=timedelta(hours=self._settings.loki_max_query_range_hours),
            max_lookback=timedelta(days=self._settings.loki_max_lookback_days),
        )
        try:
            result = await agent.run(briefing, context, images)
        finally:
            if context is not None:
                await context.aclose()

        if result.llm_turns and result.model:
            self._session.add(
                UsageRecord(
                    organization_id=actor.organization_id,
                    project_id=project.id if project else None,
                    provider=config.provider.value,
                    model=result.model[:128],
                    requests=result.llm_turns,
                    input_tokens=result.usage.input_tokens,
                    output_tokens=result.usage.output_tokens,
                    cache_read_tokens=result.usage.cache_read_tokens,
                    cache_write_tokens=result.usage.cache_write_tokens,
                    estimated_cost_usd=PricingTable(self._settings.ai_pricing_overrides).estimate(
                        result.model, result.usage
                    ),
                )
            )
        if result.reply is None:
            failure = self._runtime.redactor.redact(result.failure or "unknown error")
            return Reply(f"⚠️ I could not answer: {escape(failure)}")
        history += [
            ["developer", ("[sent an image] " if images else "") + message[:_CHAT_HISTORY_CHARS]],
            ["assistant", result.reply[:_CHAT_HISTORY_CHARS]],
        ]
        await self._runtime.redis.set(
            history_key,
            json.dumps(history[-_CHAT_HISTORY_MESSAGES:], ensure_ascii=False),
            ex=_CHAT_HISTORY_TTL_SECONDS,
        )
        return Reply(result.reply)

    # --- investigations ---------------------------------------------------------------------------
    def _investigations(self, actor: Actor) -> InvestigationService:
        return InvestigationService(
            self._session,
            actor,
            settings=self._settings,
            redis=self._runtime.redis,
            rate_limiter=self._runtime.rate_limiter,
            queue=self._queue,
        )

    async def resolve_project_for_question(
        self, actor: Actor, account: TelegramAccount, question: str
    ) -> Project | Reply:
        """Pick the project a question is about: named in the text, else the active project,
        else the only project. Otherwise ask, keeping the question for one click."""
        projects = ProjectService(self._session, actor)
        named = await projects.match_in_text(question)
        if len(named) == 1:
            return named[0]
        selected = await self._selected_project(actor, account)
        if selected is not None:
            return selected
        candidates = named or await projects.list_all()
        if not candidates:
            return Reply("Your organization has no projects yet.")
        await self._runtime.redis.set(
            PENDING_QUESTION_KEY.format(user=account.telegram_user_id),
            question,
            ex=_PENDING_TTL_SECONDS,
        )
        return Reply(
            "Which project is this about?",
            [[(p.name[:40], f"run:{p.id}")] for p in candidates[:20]],
        )

    async def pop_pending_question(self, account: TelegramAccount) -> str | None:
        value = await self._runtime.redis.getdel(
            PENDING_QUESTION_KEY.format(user=account.telegram_user_id)
        )
        return str(value) if value else None

    async def start_investigation(
        self, actor: Actor, project: Project, question: str, *, chat_id: int, message_id: int
    ) -> Investigation:
        return await self._investigations(actor).create(
            project.id,
            InvestigationCreate(question=question),
            source=InvestigationSource.TELEGRAM,
            telegram_chat_id=chat_id,
            telegram_message_id=message_id,
        )

    async def history(self, actor: Actor) -> Reply:
        items = await self._investigations(actor).list_recent_for_user(limit=_HISTORY_SIZE)
        if not items:
            return Reply("No investigations yet. Describe a problem in plain text to start one.")
        lines = ["<b>Recent investigations</b>"]
        buttons: list[list[tuple[str, str]]] = []
        for index, item in enumerate(items, start=1):
            lines.append(
                f"{index}. {format_status_line(item)} · {item.created_at:%m-%d %H:%M}\n"
                f"   <i>{escape(item.question[:80])}</i>"
            )
            if item.status in (InvestigationStatus.COMPLETED, InvestigationStatus.FAILED):
                buttons.append([(f"Report {index}", f"report:{item.id}")])
        return Reply("\n".join(lines), buttons)

    async def report_messages(self, actor: Actor, investigation_id: UUID) -> list[str]:
        service = self._investigations(actor)
        investigation = await service.get(investigation_id)
        if investigation.status.is_active:
            return [f"{format_status_line(investigation)} – the report is not ready yet."]
        try:
            report, _evidence = await service.get_report(investigation.id)
        except NotFoundError:
            return [format_failure(investigation)]
        return split_message(format_report(investigation, report))

    async def cancel_latest(self, actor: Actor) -> Reply:
        service = self._investigations(actor)
        active = [
            i for i in await service.list_recent_for_user(limit=_HISTORY_SIZE) if i.status.is_active
        ]
        if not active:
            return Reply("Nothing to cancel.")
        await service.cancel(active[0].id)
        return Reply("Cancelling the running investigation…")

    async def settings(self, actor: Actor, account: TelegramAccount) -> Reply:
        project = await self._selected_project(actor, account)
        lines = [
            "<b>Settings</b>",
            f"Role: {actor.role.value}",
            f"Active project: {escape(project.name) if project else 'none (use /projects)'}",
        ]
        if project:
            config = await resolve_effective_config(
                self._session,
                self._settings,
                organization_id=actor.organization_id,
                project_id=project.id,
            )
            lines += [
                (
                    f"AI: {escape(config.provider.value)} / {escape(config.model)} (from"
                    f" {config.source})"
                ),
                f"Budget: {config.max_tool_calls} queries, {config.max_duration_seconds}s",
            ]
        lines.append(
            f"Default window: last {self._settings.investigation_default_lookback_minutes} minutes"
        )
        return Reply("\n".join(lines))
