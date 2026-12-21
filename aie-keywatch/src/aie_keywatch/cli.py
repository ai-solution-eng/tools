"""Command line: `aie-keywatch list | check | test-email`. The CronJob runs `check`.

Everything is held in memory for the duration of a run: nothing is written to disk except the
"already notified" marker (key names and thresholds only, no tokens, no addresses).
"""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime
from typing import Annotated

import httpx
import typer
from kubernetes.client.rest import ApiException
from pydantic import ValidationError

from . import __version__
from .aie import AieClient, AieError, FileTokenSource, SecretTokenSource, TokenSource, fetch_keys
from .config import Settings
from .evaluate import matches
from .kube import core_api
from .notify import Mail, NotifyError, build_senders
from .recipients import Resolver, mask_email
from .runner import run_check
from .state import ConfigMapState, FileState, StateStore
from .status import build_summary
from .web import CachedSummary, make_server

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)
log = logging.getLogger("aie_keywatch")

EXIT_FAILED = 1  # some delivery or lookup failed (others may have succeeded)
EXIT_CONFIG = 2


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs full URLs
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _settings() -> Settings:
    try:
        return Settings()
    except ValidationError as e:
        # Field names only: values may be secrets.
        fields = ", ".join(".".join(str(p) for p in err["loc"]) or err["msg"] for err in e.errors())
        typer.echo(f"Invalid configuration: {fields}", err=True)
        raise typer.Exit(EXIT_CONFIG) from None


def _tokens(settings: Settings) -> tuple[TokenSource, object | None]:
    """Returns the token source and the Kubernetes API (if used)."""
    if settings.token_file:
        return FileTokenSource(settings.token_file), None
    if not settings.aie_user and not settings.token_secret_namespace:
        typer.echo("Set KEYWATCH_AIE_USER (or KEYWATCH_TOKEN_FILE).", err=True)
        raise typer.Exit(EXIT_CONFIG)
    api = core_api()
    return SecretTokenSource(api, settings.token_namespace, settings.token_secret_name), api


def _fail_k8s(e: ApiException) -> typer.Exit:
    hint = " (read access to the token Secret is missing)" if e.status == 403 else ""
    typer.echo(f"Kubernetes API error: HTTP {e.status} {e.reason}{hint}", err=True)
    return typer.Exit(EXIT_CONFIG)


def _store(settings: Settings, api: object | None) -> StateStore:
    if settings.state_backend == "file":
        return FileState(settings.state_file)
    if api is None:
        api = core_api()
    return ConfigMapState(api, settings.effective_state_namespace, settings.state_configmap)


@app.command("version")
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


@app.command("list")
def list_cmd() -> None:
    """Show every model API key with expiry and owner. Sends nothing."""
    _setup_logging()
    settings = _settings()
    try:
        tokens, _ = _tokens(settings)
        with httpx.Client(
            timeout=settings.http_timeout_seconds, verify=settings.tls_verify
        ) as http:
            client = AieClient(settings, tokens, http)
            fetched = fetch_keys(client)
            resolver = Resolver(client, settings.fallback_to, settings.redirect_to)
            now = datetime.now(UTC)
            typer.echo(
                f"{'KEY':<24}{'MODEL':<34}{'PROJECT':<20}{'STATUS':<8}{'EXPIRES':<18}"
                f"{'LEFT':>8}  OWNER / MAIL TO"
            )
            for k in fetched.keys:
                left = k.days_left(now)
                route = resolver.route(k.project)
                who = f"{route.owner or '-'} -> {mask_email(route.to) if route.to else 'NOBODY'}"
                watched = (
                    ""
                    if matches(k, settings.project_filter, settings.model_filter)
                    else " (not watched)"
                )
                when = k.expires.astimezone(settings.tz).strftime("%Y-%m-%d %H:%M")
                left_s = "EXPIRED" if left <= 0 else f"{left:.1f}d"
                head = f"{k.name:<24}{k.model:<34}{k.project:<20}{k.status:<8}"
                typer.echo(f"{head}{when:<18}{left_s:>8}  {who}{watched}")
            typer.echo(f"\n{len(fetched.keys)} key(s); timezone {settings.timezone}")
            for err in fetched.errors:
                typer.echo(f"warning: {err}", err=True)
    except AieError as e:
        typer.echo(f"AIE API error: {e}", err=True)
        raise typer.Exit(EXIT_CONFIG) from None
    except ApiException as e:
        raise _fail_k8s(e) from None


@app.command("check")
def check(
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show who would get which mail. Sends and saves nothing."),
    ] = False,
) -> None:
    """Email project owners about keys that crossed a threshold since the last run."""
    _setup_logging()
    settings = _settings()
    try:
        tokens, api = _tokens(settings)
        with httpx.Client(
            timeout=settings.http_timeout_seconds, verify=settings.tls_verify
        ) as http:
            client = AieClient(settings, tokens, http)
            fetched = fetch_keys(client)
            resolver = Resolver(client, settings.fallback_to, settings.redirect_to)
            # Teams gets its own client: `verify` above may be pinned to the AIE CA only.
            store = _store(settings, api)
            now = datetime.now(UTC)
            with httpx.Client(timeout=settings.http_timeout_seconds) as teams_http:
                result = run_check(
                    settings,
                    fetched.keys,
                    resolver,
                    build_senders(settings, teams_http),
                    store,
                    now,
                    dry_run,
                )
            if not dry_run:
                try:  # best effort: the status page must never make a run fail
                    store.save_summary(
                        build_summary(settings, fetched.keys, result, fetched.errors, now)
                    )
                except ApiException as e:
                    log.warning("could not save the status summary: HTTP %s", e.status)
    except AieError as e:
        typer.echo(f"AIE API error: {e}", err=True)
        raise typer.Exit(EXIT_CONFIG) from None
    except ApiException as e:
        raise _fail_k8s(e) from None

    log.info(
        "deployments' keys=%d due=%d mails=%d dry_run=%s",
        result.keys_total,
        len(result.alerts),
        len(result.mails),
        dry_run,
    )
    if dry_run:
        for m in result.mails:
            typer.echo(
                f"\n--- would send to {mask_email(m.to)} ---\nSubject: {m.subject}\n\n{m.body}"
            )
    for to in result.sent_to:
        log.info("sent to %s", to)
    problems = [*fetched.errors, *result.failures]
    for p in problems:
        log.error("%s", p)
    if problems:
        raise typer.Exit(EXIT_FAILED)


@app.command("serve")
def serve(
    host: Annotated[str, typer.Option(help="Address to listen on.")] = "0.0.0.0",  # noqa: S104
) -> None:
    """Serve the read-only status page (it reads the last run's summary; it never calls AIE)."""
    _setup_logging()
    settings = _settings()
    store = _store(settings, None)
    provider = CachedSummary(store.load_summary)
    server = make_server(
        host,
        settings.web_port,
        provider.get,
        settings.tz,
        settings.status_stale_hours,
        settings.status_detail,
    )
    log.info("status page on %s:%d (detail=%s)", host, settings.web_port, settings.status_detail)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


@app.command("test-notify")
def test_notify(
    to: Annotated[
        str,
        typer.Option("--to", help="Email address of the person to notify (Teams @mentions it)."),
    ],
) -> None:
    """Send a clearly marked test message to every configured channel (Teams and/or email)."""
    _setup_logging()
    try:
        s = Settings(domain="unused.invalid")  # the AIE URLs are not needed for this command
    except ValidationError:
        typer.echo("Invalid configuration (channel settings).", err=True)
        raise typer.Exit(EXIT_CONFIG) from None
    mail = Mail(
        to=to,
        subject="aie-keywatch test message",
        owner=None,
        critical=False,
        lines=["This is only a test. No API key is affected."],
        footer="If you can read this, notifications work.",
        notes=[],
    )
    with httpx.Client(timeout=s.http_timeout_seconds) as http:
        senders = build_senders(s, http)
        if not senders:
            typer.echo(
                "No channel configured: set KEYWATCH_TEAMS_WEBHOOK_URL or KEYWATCH_SMTP_HOST+FROM.",
                err=True,
            )
            raise typer.Exit(EXIT_CONFIG)
        failed = False
        for sender in senders:
            try:
                sender.send(mail)
                typer.echo(f"{sender.name}: sent for {mask_email(to)}")
            except NotifyError as e:
                typer.echo(f"{sender.name}: FAILED ({e})", err=True)
                failed = True
    if failed:
        raise typer.Exit(EXIT_FAILED)
