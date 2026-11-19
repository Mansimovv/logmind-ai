from __future__ import annotations

from enum import StrEnum


class UserRole(StrEnum):
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"
    VIEWER = "viewer"

    @property
    def can_manage(self) -> bool:
        """Manage projects, connections, credentials, users and AI configuration."""
        return self in (UserRole.OWNER, UserRole.ADMIN)

    @property
    def can_investigate(self) -> bool:
        return self is not UserRole.VIEWER


class ConnectionStatus(StrEnum):
    UNKNOWN = "unknown"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    FAILING = "failing"


class GrafanaAuthMethod(StrEnum):
    SERVICE_ACCOUNT_TOKEN = "service_account_token"  # noqa: S105 - enum label, not a secret
    BASIC = "basic"


class LokiMode(StrEnum):
    DIRECT = "direct"
    GRAFANA_PROXY = "grafana_proxy"


class LokiAuthMethod(StrEnum):
    NONE = "none"
    BASIC = "basic"
    BEARER = "bearer"


class InvestigationStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_active(self) -> bool:
        return self in (InvestigationStatus.QUEUED, InvestigationStatus.RUNNING)


class InvestigationSource(StrEnum):
    TELEGRAM = "telegram"
    API = "api"


class StepKind(StrEnum):
    LLM_CALL = "llm_call"
    TOOL_CALL = "tool_call"


class StepStatus(StrEnum):
    OK = "ok"
    ERROR = "error"
    REJECTED = "rejected"


class ReportOrigin(StrEnum):
    AGENT = "agent"
    FALLBACK = "fallback"


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class ActorType(StrEnum):
    USER = "user"
    TELEGRAM = "telegram"
    SYSTEM = "system"
