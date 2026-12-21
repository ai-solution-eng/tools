"""Remember which thresholds were already notified, so nobody gets the same alert twice.

The same store also keeps a small *summary* of the last run (counts, soonest expiry) that the
read-only status page shows. Neither holds tokens or email addresses.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Protocol

from kubernetes import client
from kubernetes.client.rest import ApiException

MANAGED_BY = {"app.kubernetes.io/managed-by": "aie-keywatch"}
STATE_KEY = "state.json"
SUMMARY_KEY = "summary.json"


class StateStore(Protocol):
    def load(self) -> dict[str, int]: ...
    def save(self, state: dict[str, int]) -> None: ...
    def load_summary(self) -> dict[str, Any] | None: ...
    def save_summary(self, summary: dict[str, Any]) -> None: ...


def _decode(raw: str) -> dict[str, int]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}  # corrupt state => worst case a repeated alert, never a missed one
    if not isinstance(data, dict):
        return {}
    return {str(k): int(v) for k, v in data.items() if isinstance(v, int)}


def _decode_summary(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class FileState:
    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self.summary_path = self.path.parent / (self.path.stem + ".summary.json")

    def load(self) -> dict[str, int]:
        try:
            return _decode(self.path.read_text())
        except FileNotFoundError:
            return {}

    def save(self, state: dict[str, int]) -> None:
        _atomic_write(self.path, json.dumps(state, sort_keys=True))

    def load_summary(self) -> dict[str, Any] | None:
        try:
            return _decode_summary(self.summary_path.read_text())
        except FileNotFoundError:
            return None

    def save_summary(self, summary: dict[str, Any]) -> None:
        _atomic_write(self.summary_path, json.dumps(summary, sort_keys=True))


class ConfigMapState:
    """State and summary in one ConfigMap in the app's own namespace (no PVC needed)."""

    def __init__(self, core_api: Any, namespace: str, name: str) -> None:
        self.api = core_api
        self.namespace = namespace
        self.name = name

    def _read(self) -> dict[str, str]:
        try:
            cm = self.api.read_namespaced_config_map(self.name, self.namespace)
        except ApiException as e:
            if e.status == 404:
                return {}
            raise
        return dict(cm.data or {})

    def _write(self, data: dict[str, str]) -> None:
        body = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(name=self.name, labels=MANAGED_BY), data=data
        )
        try:
            self.api.replace_namespaced_config_map(self.name, self.namespace, body)
        except ApiException as e:
            if e.status != 404:
                raise
            self.api.create_namespaced_config_map(self.namespace, body)

    def load(self) -> dict[str, int]:
        return _decode(self._read().get(STATE_KEY, "{}"))

    def save(self, state: dict[str, int]) -> None:
        data = self._read()  # keep the other key (summary)
        data[STATE_KEY] = json.dumps(state, sort_keys=True)
        self._write(data)

    def load_summary(self) -> dict[str, Any] | None:
        return _decode_summary(self._read().get(SUMMARY_KEY))

    def save_summary(self, summary: dict[str, Any]) -> None:
        data = self._read()
        data[SUMMARY_KEY] = json.dumps(summary, sort_keys=True)
        self._write(data)
