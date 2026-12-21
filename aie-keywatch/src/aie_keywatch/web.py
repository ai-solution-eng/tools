"""A tiny read-only status page (`aie-keywatch serve`), standard library only.

It shows the summary of the last check. It never talks to AIE and never sees the AIE token: its pod
only reads one ConfigMap. There is no login in front of it, so by default it shows totals only.
"""

from __future__ import annotations

import html
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

Summary = dict[str, Any]


@dataclass(frozen=True)
class Assessment:
    level: str  # ok | attention | stale | waiting
    message: str


def assess(summary: Summary | None, now: datetime, stale_hours: int) -> Assessment:
    if summary is None:
        return Assessment("waiting", "No check has run yet.")
    try:
        checked = datetime.fromisoformat(str(summary["checked_at"]))
    except (KeyError, ValueError):
        return Assessment("waiting", "The last summary is unreadable.")
    age_h = (now - checked).total_seconds() / 3600
    if age_h > stale_hours:
        return Assessment(
            "stale", f"The last check ran {age_h:.0f} hours ago. The watcher may be broken."
        )
    if summary.get("errors", 0):
        return Assessment("attention", "The last check had errors; see the job logs.")
    if summary.get("due_now", 0) or summary.get("expired", 0):
        return Assessment("attention", "Some keys are due or expired.")
    return Assessment("ok", "All watched keys are healthy.")


def public_json(summary: Summary | None, now: datetime, stale_hours: int, detail: bool) -> Summary:
    a = assess(summary, now, stale_hours)
    out: Summary = {"status": a.level, "message": a.message}
    if summary:
        keep = [
            "version",
            "checked_at",
            "keys_total",
            "watched",
            "expired",
            "due_now",
            "soonest_days",
            "notified",
            "errors",
        ]
        out.update({k: summary[k] for k in keep if k in summary})
        if detail and "keys" in summary:
            out["keys"] = summary["keys"]
    return out


_COLORS = {"ok": "#1a7f37", "attention": "#b35900", "stale": "#b00020", "waiting": "#57606a"}


def render_html(
    summary: Summary | None, now: datetime, tz: ZoneInfo, stale_hours: int, detail: bool
) -> str:
    a = assess(summary, now, stale_hours)
    e = html.escape
    rows = ""
    if summary:
        try:
            when = datetime.fromisoformat(str(summary["checked_at"])).astimezone(tz)
            when_s = when.strftime("%Y-%m-%d %H:%M %Z")
        except (KeyError, ValueError):
            when_s = "unknown"
        soonest = summary.get("soonest_days")
        facts = [
            ("Last check", when_s),
            ("API keys on the cluster", summary.get("keys_total", "?")),
            ("Keys watched", summary.get("watched", "?")),
            ("Soonest expiry", f"in {soonest} days" if soonest is not None else "none"),
            ("Due now", summary.get("due_now", "?")),
            ("Expired", summary.get("expired", "?")),
            ("Notifications sent (last run)", summary.get("notified", "?")),
            ("Errors (last run)", summary.get("errors", "?")),
            ("Version", summary.get("version", "?")),
        ]
        rows = "".join(f"<tr><th>{e(str(k))}</th><td>{e(str(v))}</td></tr>" for k, v in facts)
    table = ""
    if detail and summary and summary.get("keys"):
        body = "".join(
            "<tr>"
            + "".join(
                f"<td>{e(str(k.get(c, '')))}</td>"
                for c in ("model", "project", "status", "key", "days_left")
            )
            + "</tr>"
            for k in summary["keys"]
        )
        head = "".join(f"<th>{c}</th>" for c in ("Model", "Project", "Status", "Key", "Days left"))
        table = f"<h2>Keys</h2><table><tr>{head}</tr>{body}</table>"
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>aie-keywatch</title>"
        "<style>body{font-family:sans-serif;max-width:46rem;margin:2rem auto;padding:0 1rem}"
        "table{border-collapse:collapse;width:100%}"
        "th,td{border:1px solid #d0d7de;padding:.35rem .6rem;text-align:left}"
        ".badge{display:inline-block;padding:.2rem .7rem;border-radius:1rem;color:#fff}"
        "</style></head><body><h1>aie-keywatch</h1>"
        f"<p><span class='badge' style='background:{_COLORS[a.level]}'>{e(a.level.upper())}</span> "
        f"{e(a.message)}</p><table>{rows}</table>{table}"
        "<p style='color:#57606a'>Read-only status of the AIE API-key expiry watcher.</p>"
        "</body></html>"
    )


class CachedSummary:
    """Reads the summary at most every `ttl` seconds (a busy page cannot hammer the API)."""

    def __init__(self, loader: Callable[[], Summary | None], ttl: float = 15.0) -> None:
        self._loader, self._ttl = loader, ttl
        self._at = 0.0
        self._value: Summary | None = None

    def get(self) -> Summary | None:
        if time.monotonic() - self._at >= self._ttl or self._at == 0.0:
            try:
                self._value = self._loader()
            except Exception as e:  # keep serving the last good value; log only the type
                log.warning("could not read the summary: %s", type(e).__name__)
            self._at = time.monotonic()
        return self._value


def make_server(
    host: str,
    port: int,
    provider: Callable[[], Summary | None],
    tz: ZoneInfo,
    stale_hours: int,
    detail: bool,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "aie-keywatch"
        sys_version = ""

        def _send(self, code: int, body: str, ctype: str) -> None:
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'"
            )
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/healthz", "/readyz"):
                self._send(200, "ok\n", "text/plain")
            elif path in ("/", "/index.html"):
                self._send(
                    200,
                    render_html(provider(), clock(), tz, stale_hours, detail),
                    "text/html",
                )
            elif path == "/api/status":
                body = json.dumps(public_json(provider(), clock(), stale_hours, detail), indent=1)
                self._send(200, body + "\n", "application/json")
            else:
                self._send(404, "not found\n", "text/plain")

        do_HEAD = do_GET

        def _method_not_allowed(self) -> None:
            self.send_response(405)
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_PUT = do_DELETE = do_PATCH = _method_not_allowed

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            log.info("%s %s", self.command, self.path.split("?", 1)[0])  # no query, no client data

    return ThreadingHTTPServer((host, port), Handler)
