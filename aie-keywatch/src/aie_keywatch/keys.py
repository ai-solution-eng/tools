"""The data model: one API key of one model endpoint."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class ApiKey:
    name: str  # e.g. isvc-ep-1797593871941 (unique; used as the "already notified" key)
    model: str  # MLIS deployment name
    project: str  # AIE project name, e.g. "models" or "user-skoch"
    namespace: str  # Kubernetes namespace of the deployment, e.g. project-models
    status: str  # deployment status: Ready, Paused, ...
    created: datetime | None
    expires: datetime

    def days_left(self, now: datetime) -> float:
        return (self.expires - now).total_seconds() / 86400
