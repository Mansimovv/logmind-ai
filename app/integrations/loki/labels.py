"""Conventions for interpreting Loki label sets across very different log pipelines
(Promtail, Grafana Alloy, Docker driver, Kubernetes, OpenTelemetry)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

# Label names that commonly identify a service, in order of preference.
SERVICE_LABEL_CANDIDATES = (
    "service_name",
    "service",
    "app",
    "app_kubernetes_io_name",
    "application",
    "compose_service",
    "container",
    "container_name",
    "job",
)

# Keys that usually arrive as structured metadata rather than indexed labels; they cannot be
# used in a stream selector to re-select the same stream.
NON_INDEX_LABEL_HINTS = frozenset(
    {"trace_id", "span_id", "traceid", "spanid", "detected_level", "__stream_shard__"}
)

LEVEL_LABELS = ("level", "severity", "detected_level", "log_level", "lvl", "loglevel")


def pick_service_label(labels: Iterable[str]) -> str | None:
    available = set(labels)
    return next((name for name in SERVICE_LABEL_CANDIDATES if name in available), None)


def service_of(labels: Mapping[str, str], preferred: str | None = None) -> str | None:
    if preferred and labels.get(preferred):
        return labels[preferred]
    return next((labels[name] for name in SERVICE_LABEL_CANDIDATES if labels.get(name)), None)


# Labels that identify a single log stream (container/pod/file). Used to re-select the stream an
# entry came from when fetching surrounding context.
STREAM_IDENTITY_LABELS = (
    "cluster",
    "namespace",
    "pod",
    "container",
    "container_name",
    "compose_project",
    "compose_service",
    "service_name",
    "service",
    "app",
    "job",
    "instance",
    "host",
    "hostname",
    "filename",
)
