"""Runs one investigation end to end inside the worker: claim it, build the tool context, drive
the agent, then persist steps, cited evidence, the validated (or fallback) report and usage."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.investigator import AgentBudgets, AgentResult, InvestigationAgent, StopCode
from app.ai.prompts.investigator import build_briefing
from app.ai.providers.base import AssistantTurn, GenerationSettings, LLMProvider
from app.ai.providers.factory import ProviderNotConfiguredError, create_provider
from app.ai.providers.pricing import PricingTable
from app.ai.tools.context import ToolContext
from app.ai.tools.log_tools import TOOLS
from app.ai.tools.registry import ToolExecution, ToolRegistry
from app.core.config import AIProviderName, Settings
from app.core.logging import investigation_id_var
from app.core.runtime import Runtime
from app.integrations.factory import ConnectionClientFactory
from app.integrations.loki.logql import QueryLimits
from app.investigations.evidence import EvidenceStore
from app.investigations.report import (
    ValidatedReport,
    build_fallback_report,
    report_content,
    validate_report,
)
from app.models import (
    Investigation,
    InvestigationReport,
    InvestigationStep,
    LogEvidence,
    LokiConnection,
    Project,
    Service,
    UsageRecord,
)
from app.models.enums import InvestigationStatus, ReportOrigin, StepKind, StepStatus
from app.repositories.connections import ConnectionRepository
from app.repositories.investigations import InvestigationRepository
from app.services.ai_config import resolve_effective_config
from app.services.investigations import cancel_key

logger = logging.getLogger(__name__)
ProviderFactory = Callable[[Settings, AIProviderName], LLMProvider]
_ERROR_CHARS = 1000
_STALE_GRACE = timedelta(minutes=10)

_FAILURE_LABELS = {
    StopCode.PROVIDER_ERROR: "the AI provider returned an error",
    StopCode.REFUSAL: "the AI provider declined the request",
    StopCode.INVALID_REPORT: "the AI model did not return a valid report",
    StopCode.DURATION: "the time budget ran out",
    StopCode.TURNS: "the model turn budget ran out",
}


class ProgressSink(Protocol):
    """Receives human-readable progress (e.g. the Telegram status message)."""

    async def update(self, investigation: Investigation, stage: str) -> None: ...
    async def finished(
        self, investigation: Investigation, report: InvestigationReport | None
    ) -> None: ...


class NullProgress:
    async def update(self, investigation: Investigation, stage: str) -> None:
        return None

    async def finished(
        self, investigation: Investigation, report: InvestigationReport | None
    ) -> None:
        return None


def query_limits(settings: Settings) -> QueryLimits:
    return QueryLimits(
        max_length=settings.loki_max_query_length,
        max_range=timedelta(hours=settings.loki_max_query_range_hours),
        max_lookback=timedelta(days=settings.loki_max_lookback_days),
        max_entries=settings.loki_max_entries_limit,
    )


TOOL_STAGES = {
    "discover_services": "Discovering services",
    "discover_labels": "Inspecting labels",
    "search_logs": "Searching logs",
    "query_logql": "Running a LogQL query",
    "filter_errors": "Filtering errors",
    "analyze_errors": "Analysing error rates",
    "compare_logs": "Comparing with a baseline window",
    "correlate_errors": "Correlating across services",
    "get_log_context": "Reading surrounding log context",
    "get_connection_health": "Checking connection health",
}


@dataclass
class _StepRecorder:
    """Persists each agent step as it happens and tracks per-turn cost."""

    runtime: Runtime
    investigation: Investigation
    progress: ProgressSink
    pricing: PricingTable
    sequence: int = 0
    cost: Decimal | None = field(default_factory=lambda: Decimal(0))

    async def _save(self, step: InvestigationStep) -> None:
        self.sequence += 1
        step.investigation_id = self.investigation.id
        step.sequence = self.sequence
        async with self.runtime.session_factory() as session:
            session.add(step)
            await session.commit()

    async def on_llm_turn(self, turn: AssistantTurn, *, duration_ms: int) -> None:
        turn_cost = self.pricing.estimate(turn.model, turn.usage)
        self.cost = None if turn_cost is None or self.cost is None else self.cost + turn_cost
        names = ", ".join(call.name for call in turn.tool_calls)
        await self._save(
            InvestigationStep(
                kind=StepKind.LLM_CALL,
                status=StepStatus.OK,
                result_summary=f"{turn.stop_reason.value}: {names}"
                if names
                else turn.stop_reason.value,
                duration_ms=duration_ms,
                input_tokens=turn.usage.prompt_tokens,
                output_tokens=turn.usage.output_tokens,
            )
        )
        if not turn.tool_calls:
            await self.progress.update(self.investigation, "Writing the report")

    async def on_tool_execution(self, execution: ToolExecution) -> None:
        arguments = execution.call.arguments
        await self._save(
            InvestigationStep(
                kind=StepKind.TOOL_CALL,
                tool_name=execution.call.name[:64],
                tool_input=self.runtime.redactor.redact_mapping(arguments) if arguments else None,
                result_summary=execution.summary,
                status=execution.status,
                error=execution.error[:_ERROR_CHARS] if execution.error else None,
                duration_ms=execution.duration_ms,
            )
        )
        await self.progress.update(
            self.investigation, TOOL_STAGES.get(execution.call.name, "Investigating")
        )


@dataclass
class _Loaded:
    investigation: Investigation
    project: Project
    connections: list[LokiConnection]
    services: list[str]


async def fail_stale_investigations(runtime: Runtime) -> int:
    """Mark investigations whose run died (crashed worker, killed function) as failed."""
    now = datetime.now(UTC)
    max_duration = timedelta(seconds=runtime.settings.investigation_max_duration_seconds)
    async with runtime.session_factory() as session:
        count = await InvestigationRepository(session).fail_stale(
            started_before=now - max_duration - _STALE_GRACE, now=now
        )
        await session.commit()
    if count:
        logger.warning("marked %d stale investigations as failed", count)
    return count


class InvestigationRunner:
    def __init__(
        self,
        runtime: Runtime,
        *,
        provider_factory: ProviderFactory = create_provider,
        client_factory: ConnectionClientFactory | None = None,
        pricing: PricingTable | None = None,
        progress: ProgressSink | None = None,
    ) -> None:
        self._runtime = runtime
        self._settings = runtime.settings
        self._provider_factory = provider_factory
        self._clients = client_factory or ConnectionClientFactory(
            runtime.settings, runtime.outbound_policy, runtime.secret_box
        )
        self._pricing = pricing or PricingTable(runtime.settings.ai_pricing_overrides)
        self._progress = progress or NullProgress()

    async def _claim(self, investigation_id: UUID) -> bool:
        async with self._runtime.session_factory() as session:
            result = await session.execute(
                update(Investigation)
                .where(
                    Investigation.id == investigation_id,
                    Investigation.status == InvestigationStatus.QUEUED,
                )
                .values(status=InvestigationStatus.RUNNING, started_at=datetime.now(UTC))
            )
            await session.commit()
            return bool(getattr(result, "rowcount", 0))

    async def _load(self, session: AsyncSession, investigation_id: UUID) -> _Loaded:
        investigation = await session.get(Investigation, investigation_id)
        project = await session.get(Project, investigation.project_id) if investigation else None
        if investigation is None or project is None:
            raise LookupError("the investigation or its project was deleted")
        connections = await ConnectionRepository(session).list_loki(project.id)
        services = await session.scalars(
            select(Service.label_value)
            .where(Service.project_id == project.id)
            .order_by(Service.label_value)
            .distinct()
        )
        return _Loaded(investigation, project, connections, list(services))

    async def run(self, investigation_id: UUID) -> InvestigationStatus | None:
        token = investigation_id_var.set(str(investigation_id))
        try:
            if not await self._claim(investigation_id):
                logger.info("investigation is not queued; skipping")
                return None
            return await self._run_claimed(investigation_id)
        finally:
            investigation_id_var.reset(token)

    async def _run_claimed(self, investigation_id: UUID) -> InvestigationStatus:
        async with self._runtime.session_factory() as session:
            loaded = await self._load(session, investigation_id)
            config = await resolve_effective_config(
                session,
                self._settings,
                organization_id=loaded.investigation.organization_id,
                project_id=loaded.project.id,
            )
        investigation = loaded.investigation
        await self._progress.update(investigation, "Starting the investigation")

        if not loaded.connections:
            return await self._finish_without_agent(
                investigation, "The project has no Loki connection."
            )
        try:
            provider = self._provider_factory(self._settings, config.provider)
        except ProviderNotConfiguredError as exc:
            return await self._finish_without_agent(investigation, str(exc))

        now = datetime.now(UTC)
        default_start = now - timedelta(
            minutes=self._settings.investigation_default_lookback_minutes
        )
        window = (
            investigation.time_range_start or default_start,
            investigation.time_range_end or now,
        )
        evidence = EvidenceStore(self._runtime.redactor)
        context = ToolContext(
            connections=loaded.connections,
            client_provider=self._clients.loki,
            evidence=evidence,
            limits=query_limits(self._settings),
            default_limit=self._settings.loki_default_entries_limit,
            max_series=self._settings.loki_max_series,
            window=window,
        )
        recorder = _StepRecorder(self._runtime, investigation, self._progress, self._pricing)
        agent = InvestigationAgent(
            provider,
            GenerationSettings(
                model=config.model,
                max_output_tokens=self._settings.ai_max_output_tokens,
                reasoning_effort=config.reasoning_effort,
            ),
            ToolRegistry(
                TOOLS, max_result_chars=self._settings.investigation_tool_result_max_chars
            ),
            AgentBudgets(
                max_tool_calls=config.max_tool_calls,
                max_llm_turns=self._settings.investigation_max_llm_turns,
                max_duration_seconds=config.max_duration_seconds,
                max_total_tokens=config.max_total_tokens,
                max_context_tokens=self._settings.investigation_max_context_tokens,
            ),
            observer=recorder,
            is_cancelled=lambda: self._is_cancelled(investigation_id),
        )
        briefing = build_briefing(
            question=investigation.question,
            project=loaded.project,
            connections=loaded.connections,
            known_services=loaded.services,
            window=window,
            now=datetime.now(UTC),
            max_tool_calls=config.max_tool_calls,
        )
        try:
            result = await agent.run(briefing, context)
        except Exception:
            logger.exception("investigation agent crashed")
            result = AgentResult(draft=None, stop_reason="internal_error", failure="internal error")
        finally:
            await context.aclose()
        return await self._persist(
            investigation, result, evidence, context, recorder, config.provider.value
        )

    async def _is_cancelled(self, investigation_id: UUID) -> bool:
        return bool(await self._runtime.redis.exists(cancel_key(investigation_id)))

    async def _finish_without_agent(
        self, investigation: Investigation, message: str
    ) -> InvestigationStatus:
        async with self._runtime.session_factory() as session:
            row = await session.get(Investigation, investigation.id)
            if row is None:  # deleted together with its project
                return InvestigationStatus.FAILED
            row.status = InvestigationStatus.FAILED
            row.stop_reason = "configuration"
            row.error_message = message[:_ERROR_CHARS]
            row.finished_at = datetime.now(UTC)
            await session.commit()
            await self._progress.finished(row, None)
        return InvestigationStatus.FAILED

    async def _persist(
        self,
        investigation: Investigation,
        result: AgentResult,
        evidence: EvidenceStore,
        context: ToolContext,
        recorder: _StepRecorder,
        provider_name: str,
    ) -> InvestigationStatus:
        report: ValidatedReport | None
        if result.stop_reason == StopCode.CANCELLED:
            status, report, origin = InvestigationStatus.CANCELLED, None, None
        elif result.draft is not None:
            status, report, origin = (
                InvestigationStatus.COMPLETED,
                validate_report(result.draft, evidence),
                ReportOrigin.AGENT,
            )
        else:
            reason = _FAILURE_LABELS.get(result.stop_reason, "an internal error occurred")
            status, report, origin = (
                InvestigationStatus.FAILED,
                build_fallback_report(evidence, reason),
                ReportOrigin.FALLBACK,
            )

        model = result.models[-1] if result.models else investigation.ai_model
        now = datetime.now(UTC)
        async with self._runtime.session_factory() as session:
            row = await session.get(Investigation, investigation.id)
            if row is None:  # deleted together with its project while running
                logger.warning("investigation deleted while running; result discarded")
                return status
            row.status = status
            row.stop_reason = result.stop_reason
            row.finished_at = now
            row.ai_model = model[:128]
            row.error_message = (
                self._runtime.redactor.redact(result.failure)[:_ERROR_CHARS]
                if result.failure
                else None
            )
            row.llm_turns = result.llm_turns
            row.tool_calls_count = result.tool_calls
            row.input_tokens = result.usage.input_tokens
            row.output_tokens = result.usage.output_tokens
            row.cache_read_tokens = result.usage.cache_read_tokens
            row.cache_write_tokens = result.usage.cache_write_tokens
            row.estimated_cost_usd = recorder.cost if result.llm_turns else Decimal(0)

            stored_report = None
            if report is not None and origin is not None:
                for item in report.cited:
                    session.add(
                        LogEvidence(
                            investigation_id=row.id,
                            ref=item.ref,
                            loki_connection_id=item.connection_id,
                            timestamp=item.timestamp,
                            timestamp_ns=item.timestamp_ns,
                            labels=item.labels,
                            service=(item.service or "")[:255] or None,
                            level=(item.level or "")[:32] or None,
                            signature=item.signature,
                            line=item.line,
                        )
                    )
                stored_report = InvestigationReport(
                    investigation_id=row.id,
                    origin=origin,
                    summary=report.draft.summary,
                    confidence=report.confidence,
                    evidence_sufficient=report.draft.evidence_sufficient,
                    content=report_content(
                        report, extra=self._report_extra(row, result, context, evidence)
                    ),
                )
                session.add(stored_report)
            if result.llm_turns:
                session.add(
                    UsageRecord(
                        organization_id=row.organization_id,
                        project_id=row.project_id,
                        investigation_id=row.id,
                        provider=provider_name,
                        model=model[:128],
                        requests=result.llm_turns,
                        input_tokens=result.usage.input_tokens,
                        output_tokens=result.usage.output_tokens,
                        cache_read_tokens=result.usage.cache_read_tokens,
                        cache_write_tokens=result.usage.cache_write_tokens,
                        estimated_cost_usd=recorder.cost,
                    )
                )
            await session.commit()
            await self._runtime.redis.delete(cancel_key(row.id))
            logger.info(
                "investigation finished: status=%s stop=%s", status.value, result.stop_reason
            )
            await self._progress.finished(row, stored_report)
        return status

    @staticmethod
    def _report_extra(
        row: Investigation, result: AgentResult, context: ToolContext, evidence: EvidenceStore
    ) -> dict[str, Any]:
        return {
            "stop_reason": result.stop_reason,
            "window": {
                "start": row.time_range_start.isoformat() if row.time_range_start else None,
                "end": row.time_range_end.isoformat() if row.time_range_end else None,
            },
            "queries_executed": [
                {
                    "tool": q.tool,
                    "connection": q.connection,
                    "query": q.query,
                    "kind": q.kind,
                    "start": q.start.isoformat(),
                    "end": q.end.isoformat(),
                    "results": q.results,
                    "duration_ms": q.duration_ms,
                }
                for q in context.queries
            ],
            "evidence_collected": len(evidence),
            "evidence_dropped": evidence.dropped,
        }
