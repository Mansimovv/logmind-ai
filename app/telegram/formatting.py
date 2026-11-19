"""Telegram HTML rendering. Every dynamic value is HTML-escaped; log excerpts come from the
stored evidence, never from model text."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from html import escape
from typing import Any

from app.models import Investigation, InvestigationReport
from app.models.enums import InvestigationStatus

TELEGRAM_LIMIT = 4096
_EVIDENCE_LINES = 8
_EVIDENCE_CHARS = 220
_STATUS_LABELS = {
    InvestigationStatus.QUEUED: "Queued",
    InvestigationStatus.RUNNING: "Investigating",
    InvestigationStatus.COMPLETED: "Completed",
    InvestigationStatus.FAILED: "Did not complete",
    InvestigationStatus.CANCELLED: "Cancelled",
}


def split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Split on line boundaries so HTML tags (which never span lines here) stay balanced."""
    chunks: list[str] = []
    current = ""
    for original in text.split("\n"):
        line = original
        while len(line) > limit:  # a single oversized line: hard split (plain text only)
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _time(moment: datetime | None) -> str:
    return f"{moment:%Y-%m-%d %H:%M} UTC" if moment else "?"


def format_progress(investigation: Investigation, stage: str, elapsed_seconds: float) -> str:
    return (
        f"<b>Investigating</b> · {escape(stage)}\n"
        f"<i>{escape(investigation.question[:200])}</i>\n"
        f"Elapsed: {int(elapsed_seconds)}s · /cancel to stop"
    )


def format_status_line(investigation: Investigation) -> str:
    label = _STATUS_LABELS.get(investigation.status, investigation.status.value)
    duration = investigation.duration_seconds
    suffix = f" in {int(duration)}s" if duration is not None else ""
    return f"<b>{label}</b>{suffix}"


def _refs(refs: Sequence[str]) -> str:
    return f" <code>[{escape(', '.join(refs))}]</code>" if refs else ""


def format_report(investigation: Investigation, report: InvestigationReport) -> str:
    content: dict[str, Any] = report.content
    lines = [
        format_status_line(investigation),
        f"<i>{escape(investigation.question[:300])}</i>",
        "",
        f"<b>Summary</b>\n{escape(report.summary)}",
        "",
        f"Confidence: <b>{escape(report.confidence.value)}</b>"
        + ("" if report.evidence_sufficient else " · evidence insufficient"),
    ]
    if services := content.get("affected_services"):
        lines.append(f"Affected services: {escape(', '.join(services))}")
    if report.origin.value == "fallback":
        lines.append(
            "<i>Automated analysis did not finish; this report lists only collected facts.</i>"
        )

    sections: list[tuple[str, list[str]]] = [
        (
            "Confirmed observations",
            [
                f"• {escape(o['statement'])}{_refs(o['evidence_refs'])}"
                for o in content.get("observations", [])
            ],
        ),
        (
            "Hypotheses",
            [
                (
                    f"• <b>{escape(h['strength'])}</b>:"
                    f" {escape(h['statement'])}{_refs(h['evidence_refs'])}"
                )
                + (f"\n  <i>{escape(h['reasoning'])}</i>" if h.get("reasoning") else "")
                for h in content.get("hypotheses", [])
            ],
        ),
        ("Unknowns", [f"• {escape(u)}" for u in content.get("unknowns", [])]),
        (
            "Recommendations",
            [
                f"• [{escape(r['priority'])}] {escape(r['action'])}"
                + (f" — {escape(r['rationale'])}" if r.get("rationale") else "")
                for r in content.get("recommendations", [])
            ],
        ),
    ]
    for title, items in sections:
        if items:
            lines += ["", f"<b>{title}</b>", *items]

    timeline = content.get("timeline", [])[:_EVIDENCE_LINES]
    if timeline:
        lines += ["", "<b>Key evidence</b>"]
        for item in timeline:
            stamp = str(item.get("timestamp", ""))[:19].replace("T", " ")
            service = f" {item['service']}" if item.get("service") else ""
            lines.append(
                f"<code>{escape(item['ref'])}</code> {escape(stamp)}{escape(service)}\n"
                f"<code>{escape(str(item.get('line', ''))[:_EVIDENCE_CHARS])}</code>"
            )

    window = content.get("window") or {}
    start = escape(str(window.get("start", ""))[:16])
    end = escape(str(window.get("end", ""))[:16])
    tokens = (
        investigation.input_tokens
        + investigation.cache_read_tokens
        + investigation.cache_write_tokens
        + investigation.output_tokens
    )
    cost = investigation.estimated_cost_usd
    queries = investigation.tool_calls_count
    footer = f"Window {start} → {end} UTC · {queries} queries · {tokens} tokens"
    if cost is not None:
        footer += f" · ~${cost:.4f}"
    footer += f" · {escape(investigation.ai_model)}"
    lines += ["", f"<i>{footer}</i>", f"<i>ID {investigation.id}</i>"]
    return "\n".join(lines)


def format_failure(investigation: Investigation) -> str:
    reason = investigation.error_message or "unknown reason"
    question = escape(investigation.question[:200])
    return f"{format_status_line(investigation)}\n<i>{question}</i>\n{escape(reason)}"


def format_error_patterns(service_scope: str, minutes: int, data: dict[str, Any]) -> str:
    patterns = data.get("patterns", [])
    header = f"<b>Errors in the last {minutes} min</b> · {escape(service_scope)}"
    if not patterns:
        return f"{header}\nNo error-like log lines found."
    lines = [
        header,
        f"{data.get('errors', 0)} errors in {data.get('distinct_patterns', 0)} patterns"
        + (" (sample limit reached)" if data.get("limit_reached") else ""),
        "",
    ]
    for pattern in patterns[:10]:
        service = escape(pattern.get("service") or "unknown")
        last = escape(pattern["last"][11:19])
        lines.append(
            f"<b>{pattern['count']}×</b> {service} · last {last}\n"
            f"<code>{escape(pattern['sample'][:200])}</code>"
        )
    lines += ["", "Ask a question in plain text to start an AI investigation."]
    return "\n".join(lines)
