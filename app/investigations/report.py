"""The investigation report: the schema the model must answer with, the semantic checks applied
to it, and the deterministic fallback used when the model cannot produce one.

Claims must cite evidence references (E1, E2 ...). Validation removes references that do not
exist, demotes claims whose evidence disappears, and caps confidence when evidence is thin, so
the stored report never asserts more than the collected logs support.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.integrations.loki.client import from_ns
from app.investigations.evidence import EvidenceItem, EvidenceStore
from app.investigations.processing import group_entries, is_error_like
from app.models.enums import Confidence

MAX_CITED_EVIDENCE = 60
_REF = re.compile(r"^E\d{1,5}$")
_EXCERPT_CHARS = 400


class Observation(BaseModel):
    statement: str = Field(description="A fact directly visible in the cited log entries.")
    evidence_refs: list[str] = Field(description="Evidence references, e.g. ['E3', 'E7'].")


class Hypothesis(BaseModel):
    statement: str
    strength: Literal["strong", "weak"] = Field(
        description="strong: directly supported by cited evidence; weak: plausible but indirect."
    )
    reasoning: str
    evidence_refs: list[str]


class Recommendation(BaseModel):
    action: str = Field(description="A concrete next step for a human operator.")
    rationale: str
    priority: Literal["high", "medium", "low"]


class ReportDraft(BaseModel):
    """The final answer of an investigation, as produced by the model."""

    summary: str = Field(description="Two to four sentences answering the user's question.")
    evidence_sufficient: bool = Field(
        description="False when the logs were not enough to determine the cause."
    )
    confidence: Literal["high", "medium", "low"]
    affected_services: list[str]
    observations: list[Observation] = Field(description="Confirmed facts; each cites evidence.")
    hypotheses: list[Hypothesis]
    unknowns: list[str] = Field(description="What could not be determined from the logs.")
    recommendations: list[Recommendation]


@dataclass
class ValidatedReport:
    draft: ReportDraft
    confidence: Confidence
    cited: list[EvidenceItem]
    notes: list[str] = field(default_factory=list)


def _clean_refs(refs: list[str], evidence: EvidenceStore, notes: list[str]) -> list[str]:
    valid: list[str] = []
    for raw in refs:
        ref = raw.strip().upper()
        if _REF.fullmatch(ref) and ref in evidence:
            if ref not in valid:
                valid.append(ref)
        else:
            notes.append(f"removed unknown evidence reference '{raw[:20]}'")
    return valid


def validate_report(draft: ReportDraft, evidence: EvidenceStore) -> ValidatedReport:
    notes: list[str] = []
    observations: list[Observation] = []
    unknowns = list(draft.unknowns)
    for observation in draft.observations:
        refs = _clean_refs(observation.evidence_refs, evidence, notes)
        if refs:
            observations.append(Observation(statement=observation.statement, evidence_refs=refs))
        else:
            # An uncited "fact" is not a confirmed observation.
            unknowns.append(f"Unverified (no supporting log evidence): {observation.statement}")
            notes.append("moved an uncited observation to unknowns")

    hypotheses: list[Hypothesis] = []
    for hypothesis in draft.hypotheses:
        refs = _clean_refs(hypothesis.evidence_refs, evidence, notes)
        strength = hypothesis.strength
        if strength == "strong" and not refs:
            strength = "weak"
            notes.append("downgraded a strong hypothesis without valid evidence to weak")
        hypotheses.append(
            hypothesis.model_copy(update={"evidence_refs": refs, "strength": strength})
        )

    sufficient = draft.evidence_sufficient and bool(observations)
    confidence = Confidence(draft.confidence)
    if not observations:
        confidence = Confidence.LOW
    elif not sufficient and confidence is Confidence.HIGH:
        confidence = Confidence.MEDIUM
    if confidence.value != draft.confidence:
        notes.append(f"confidence capped to {confidence.value} by available evidence")

    cleaned = draft.model_copy(
        update={
            "observations": observations,
            "hypotheses": hypotheses,
            "unknowns": unknowns,
            "evidence_sufficient": sufficient,
            "confidence": confidence.value,
        }
    )
    cited_refs: list[str] = []
    for ref_list in [o.evidence_refs for o in observations] + [h.evidence_refs for h in hypotheses]:
        for ref in ref_list:
            if ref not in cited_refs:
                cited_refs.append(ref)
    cited = [item for ref in cited_refs[:MAX_CITED_EVIDENCE] if (item := evidence.get(ref))]
    return ValidatedReport(draft=cleaned, confidence=confidence, cited=cited, notes=notes)


def build_fallback_report(evidence: EvidenceStore, reason: str) -> ValidatedReport:
    """A report built only from collected evidence, without model reasoning."""
    errors = [item for item in evidence if is_error_like(item.level, item.exception, item.line)]
    groups = group_entries(errors)[:5]
    observations = [
        Observation(
            statement=(
                f"{group.count} error entr{'y' if group.count == 1 else 'ies'}"
                f"{f' in {group.service}' if group.service else ''} between "
                f"{from_ns(group.first_ns):%Y-%m-%d %H:%M:%S} and "
                f"{from_ns(group.last_ns):%H:%M:%S} UTC matching: "
                f"{group.sample_line[:160]}"
            ),
            evidence_refs=group.refs,
        )
        for group in groups
    ]
    if observations:
        summary = (
            f"The automated analysis did not complete ({reason}). "
            f"The logs collected so far contain {len(errors)} error entries in "
            f"{len(group_entries(errors))} distinct patterns; the most frequent are listed below."
        )
    else:
        summary = (
            f"The automated analysis did not complete ({reason}) and no error entries were "
            "collected before it stopped."
        )
    draft = ReportDraft(
        summary=summary,
        evidence_sufficient=False,
        confidence="low",
        affected_services=sorted({g.service for g in groups if g.service}),
        observations=observations,
        hypotheses=[],
        unknowns=["The root cause was not determined because the AI analysis did not finish."],
        recommendations=[
            Recommendation(
                action="Re-run the investigation, or narrow it to one service and a shorter "
                "window.",
                rationale="A smaller scope needs fewer queries and model turns.",
                priority="medium",
            )
        ],
    )
    return validate_report(draft, evidence)


def evidence_excerpt(item: EvidenceItem) -> dict[str, Any]:
    return {
        "ref": item.ref,
        "timestamp": item.timestamp.isoformat(),
        "service": item.service,
        "level": item.level,
        "line": item.line[:_EXCERPT_CHARS],
    }


def report_content(report: ValidatedReport, *, extra: dict[str, Any]) -> dict[str, Any]:
    """The JSON stored in InvestigationReport.content. Timeline entries come from the evidence
    store, never from model text."""
    timeline = sorted(report.cited, key=lambda item: item.timestamp_ns)
    return {
        **report.draft.model_dump(),
        "timeline": [evidence_excerpt(item) for item in timeline],
        "validation_notes": report.notes,
        **extra,
    }
