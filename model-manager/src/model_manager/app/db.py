"""AIOLI packaged-models DB client.

Reads the DB password from a Kubernetes Secret, connects to the AIOLI
PostgreSQL database, and inserts model configurations into the
packaged_models table.

VERSIONS ARE ASSIGNED HERE, NOT AUTHORED.  The catalog stores version 1 for
every configuration; a push lands as v1 when the name is new on this MLIS
instance and as max(version)+1 when the name already exists with a different
configuration.  An identical configuration is skipped rather than versioned
up, so re-pushing is idempotent.  See versioning.py for the rules.

LEAST PRIVILEGE ON THE WRITE PATH.  The connection is the MLIS application
database, configured by aioli.dbUser (AIOLI_DB_USER), whose documented default
is the `postgres` superuser.  Application writes need INSERT/UPDATE on
packaged_models only, so a write that would run as a superuser is refused
unless the operator explicitly accepts the risk with
AIOLI_DB_ALLOW_SUPERUSER=true; a least-privilege role is the safer answer.
The read paths are safe either way: they open every session with
`-c default_transaction_read_only=on`.

All blocking DB calls are pushed to a thread so the FastAPI event loop is
not blocked.
"""

import asyncio
import logging
import os
import re
from collections.abc import Sequence

import psycopg2
from psycopg2.extras import Json

from .k8s import K8sClient
from .versioning import FINGERPRINT_COLUMNS, plan_push, resolve_project

log = logging.getLogger(__name__)

COLUMNS = [
    "name",
    "version",
    "description",
    "uri",
    "image",
    "registry",
    "arguments",
    "environment",
    "resource_request_cpu",
    "resource_request_memory",
    "resource_request_gpu",
    "resource_limit_cpu",
    "resource_limit_memory",
    "resource_limit_gpu",
    "resource_gpu_type",
    "model_format",
    "caching_enabled",
    "project",
    "metadata",
]
JSONB_COLUMNS = {"environment", "metadata"}
BOOL_COLUMNS = {"caching_enabled"}

# The row shape plan_push() expects: the assigned version plus every column
# that defines the deployment (versioning.FINGERPRINT_COLUMNS).
EXISTING_COLUMNS = ("version", *FINGERPRINT_COLUMNS)

# ---- static SQL, built ONCE at import ---------------------------------------
#
# The statements below are module constants assembled at import time from the
# frozen tuples above.  The ONLY text interpolated into SQL is that tuple of
# column names: it is a module literal, never request data, never read from
# config or the environment, and _identifier_list() refuses at import time
# anything that is not a plain SQL identifier.  Values always travel as %s bind
# parameters, so no request can reach the query text.  Building the statement
# OUTSIDE the cursor.execute(...) call is deliberate: it keeps the executed
# text provably static for a reader and for a SAST rule.
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _identifier_list(columns: Sequence[str]) -> str:
    """Comma-separated column names, refusing anything that is not an identifier."""
    invalid = [column for column in columns if not _IDENTIFIER_RE.match(column)]
    if invalid:
        raise RuntimeError(f"SQL column names must be plain identifiers, got {invalid!r}")
    return ", ".join(columns)


def _select_existing_rows_sql() -> str:
    """The SELECT plan_push() needs, filtered by one bind-parameter name."""
    return f"SELECT {_identifier_list(EXISTING_COLUMNS)} FROM packaged_models WHERE name = %s ORDER BY version"


def _insert_packaged_model_sql() -> str:
    """The single-row INSERT; one %s bind parameter per COLUMNS entry."""
    placeholders = ", ".join(["%s"] * len(COLUMNS))
    return f"INSERT INTO packaged_models ({_identifier_list(COLUMNS)}) VALUES ({placeholders}) RETURNING id"


EXISTING_ROWS_SQL = _select_existing_rows_sql()
INSERT_PACKAGED_MODEL_SQL = _insert_packaged_model_sql()

# ---- least-privilege write guard -------------------------------------------
#
# The AIOLI role is operator-configured (aioli.dbUser / AIOLI_DB_USER) and the
# platform's documented default is the `postgres` superuser.  Application
# writes need INSERT/UPDATE on packaged_models -- never DDL, other schemas or
# other tables -- so a write that would run as a superuser is refused unless the
# operator explicitly accepts that risk with AIOLI_DB_ALLOW_SUPERUSER=true.  The
# privileged path is therefore an explicit, logged decision instead of a silent
# default; the read paths stay safe either way because they force a read-only
# session (options="-c default_transaction_read_only=on").
ALLOW_SUPERUSER_ENV = "AIOLI_DB_ALLOW_SUPERUSER"
_WRITE_ROLE_PROBE_SQL = "SELECT current_setting('is_superuser')"
_SUPERUSER_VALUES = {"on", "true", "t", "1", "yes"}
_WRITE_REFUSED_HINT = (
    f"set {ALLOW_SUPERUSER_ENV}=true to accept writing as a superuser, or point "
    "aioli.dbUser at a role that only has INSERT/UPDATE on packaged_models"
)


class AioliDBError(RuntimeError):
    """A database operation refused rather than run with excessive privilege."""


def _env_flag(name: str, default: bool = False) -> bool:
    """A boolean from the environment; unset or empty takes the default."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _write_refused(message: str) -> Exception:
    """The exception to raise for a refused write.

    psycopg2's OperationalError when the driver is real, because the HTTP routes
    map psycopg2.Error to a 502 that carries this message; the plain fallback
    keeps the module importable where the driver is a test shim.
    """
    error_type = getattr(psycopg2, "OperationalError", None)
    if isinstance(error_type, type) and issubclass(error_type, Exception):
        return error_type(message)
    return AioliDBError(message)


class AioliDB:
    def __init__(
        self,
        k8s: K8sClient,
        host: str,
        port: int,
        dbname: str,
        user: str,
        secret_name: str,
        secret_ns: str,
        secret_key: str,
        default_project: str = "",
        allow_superuser: bool | None = None,
    ):
        self.k8s = k8s
        self.host = host
        self.port = port
        self.dbname = dbname
        self.user = user
        self.secret_name = secret_name
        self.secret_ns = secret_ns
        self.secret_key = secret_key
        self.default_project = default_project
        # Explicit argument > environment opt-out > refuse (see _guard_write_role).
        self.allow_superuser = _env_flag(ALLOW_SUPERUSER_ENV) if allow_superuser is None else bool(allow_superuser)
        self._warned_superuser = False
        if self.allow_superuser:
            log.warning(
                "%s is set: AIOLI database writes will run even if role %r is a superuser; "
                "a least-privilege role is still the safer configuration",
                ALLOW_SUPERUSER_ENV,
                self.user,
            )

    async def _password(self) -> str:
        data = await self.k8s.read_secret(self.secret_ns, self.secret_name)
        return data[self.secret_key]

    def _guard_write_role(self, conn) -> None:
        """Refuse an application write that would run as a database superuser.

        Least privilege is a runtime property of the connected role, not of the
        config file: aioli.dbUser is whatever the operator points it at, and the
        documented default is `postgres`.  The probe is one cheap catalog read
        per write connection; the opt-out (AIOLI_DB_ALLOW_SUPERUSER) is the
        operator accepting the risk, and using it is logged.
        """
        with conn.cursor() as cur:
            cur.execute(_WRITE_ROLE_PROBE_SQL)
            row = cur.fetchone()
        is_superuser = str(row[0] if row else "").strip().lower() in _SUPERUSER_VALUES
        if not is_superuser:
            return
        if not self.allow_superuser:
            raise _write_refused(
                f"refusing to write to the AIOLI database as superuser role {self.user!r}: "
                f"application writes need INSERT/UPDATE on packaged_models only; {_WRITE_REFUSED_HINT}"
            )
        if not self._warned_superuser:
            log.warning(
                "writing to the AIOLI database as superuser role %r because %s is set; "
                "a least-privilege role is still the safer configuration",
                self.user,
                ALLOW_SUPERUSER_ENV,
            )
            self._warned_superuser = True

    async def push_batch(
        self, configs: list[dict], project: str = "", apply_default_project: bool = True
    ) -> list[dict]:
        """Insert configs into packaged_models. Returns per-config results.

        "project" is the project picked for this push (the UI's optional
        namespace field); it files a config that names no project of its own.

        apply_default_project=False is for an EDIT of an existing row: the row
        already holds the project it was filed under, and re-applying the chart
        default would rewrite that column, change the configuration fingerprint,
        and mint a version even when the operator changed nothing.
        """
        password = await self._password()
        return await asyncio.to_thread(self._push_sync, configs, password, project, apply_default_project)

    async def fetch_packaged_uris(self) -> list[tuple[str, str]]:
        """Read-only SELECT of packaged_models (name, uri) for the GC cross-check.

        db.py connects as the postgres superuser — this connection is used
        ONLY for this constant SELECT (no parameters, no writes, no DDL):
        the GC's AIOLI access is strictly read-only by construction. Rows
        with a NULL/empty uri still come back (name, '') so callers can log
        them; the gc matching treats '' as non-matching.
        """
        password = await self._password()
        return await asyncio.to_thread(self._fetch_packaged_uris_sync, password)

    def _fetch_packaged_uris_sync(self, password: str) -> list[tuple[str, str]]:
        conn = psycopg2.connect(
            host=self.host,
            port=self.port,
            dbname=self.dbname,
            user=self.user,
            password=password,
            connect_timeout=10,
            options="-c default_transaction_read_only=on",
        )
        try:
            with conn, conn.cursor() as cur:
                cur.execute("SELECT name, uri FROM packaged_models ORDER BY name")
                return [(str(name), uri or "") for name, uri in cur.fetchall()]
        finally:
            conn.close()

    async def update_packaged_description(self, model_id: str, description: str) -> int:
        """Rewrite the description of one version IN PLACE.  Returns rows hit.

        Description is cosmetic: versioning.py deliberately leaves it out of the
        configuration fingerprint so a typo fix cannot mint a version.  That is
        right for the sequence, but it must not mean the edit is dropped -- so a
        description-only change lands here instead of in a new row.
        """
        password = await self._password()
        return await asyncio.to_thread(self._update_description_sync, model_id, description, password)

    def _update_description_sync(self, model_id: str, description: str, password: str) -> int:
        conn = psycopg2.connect(
            host=self.host,
            port=self.port,
            dbname=self.dbname,
            user=self.user,
            password=password,
            connect_timeout=10,
        )
        try:
            self._guard_write_role(conn)
            with conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE packaged_models SET description = %s WHERE id::text = %s",
                    (description, model_id),
                )
                return cur.rowcount
        finally:
            conn.close()

    async def fetch_packaged_models(self) -> list[dict]:
        """Every packaged-model row, for the Packaged Models tab.

        SELECT * on purpose: the row IS the object (resources, environment,
        arguments, project, format) and MLIS adds columns between releases.
        Naming them here would turn an upstream schema addition into a 500 on a
        page whose whole job is to show what is there.  Read-only connection,
        like fetch_packaged_uris.  The version column stays an int: it is the
        sequence MLIS assigns, and the tab sorts on it.
        """
        password = await self._password()
        return await asyncio.to_thread(self._fetch_packaged_models_sync, password)

    def _fetch_packaged_models_sync(self, password: str) -> list[dict]:
        conn = psycopg2.connect(
            host=self.host,
            port=self.port,
            dbname=self.dbname,
            user=self.user,
            password=password,
            connect_timeout=10,
            options="-c default_transaction_read_only=on",
        )
        try:
            with conn, conn.cursor() as cur:
                cur.execute("SELECT * FROM packaged_models ORDER BY name, version")
                columns = [column[0] for column in cur.description]
                return [dict(zip(columns, row)) for row in cur.fetchall()]
        finally:
            conn.close()

    def _push_sync(
        self, configs: list[dict], password: str, project: str = "", apply_default_project: bool = True
    ) -> list[dict]:
        results = []
        conn = psycopg2.connect(
            host=self.host,
            port=self.port,
            dbname=self.dbname,
            user=self.user,
            password=password,
            connect_timeout=10,
        )
        try:
            self._guard_write_role(conn)
            with conn, conn.cursor() as cur:
                for cfg in configs:
                    prepared = self._with_default_project(cfg, project) if apply_default_project else cfg
                    results.append(self._push_one(cur, prepared))
        finally:
            conn.close()
        return results

    def _with_default_project(self, cfg: dict, project: str = "") -> dict:
        """Fill in the project a config names no project of its own.

        Resolution: explicit entry > the project picked for this push (the UI's
        namespace field) > catalog.defaultProject.  The winner is canonicalised
        by resolve_project(): a PCAI project-<name> namespace is accepted and
        its prefix stripped, so the namespace and the MLIS project name are the
        same configuration.  Applied BEFORE the fingerprint, not at INSERT
        time: the stored row and every later push of the same configuration
        must agree, or each re-push would look like a new configuration and
        mint a version every time.  With nothing set the config is returned
        untouched (the historical behaviour: MLIS rows carry project "" and
        only show under "All projects").
        """
        resolved = resolve_project(cfg, project, self.default_project)
        if resolved == str(cfg.get("project") or "").strip():
            return cfg
        return {**cfg, "project": resolved}

    @staticmethod
    def _existing_rows(cur, name: str) -> list[dict]:
        """Every packaged_models row already holding this name.

        One SELECT per config, not one per column: plan_push() needs the
        whole set to tell "identical configuration" (skip) from "same name,
        different configuration" (version up), and the same transaction sees
        earlier inserts of the same batch.  The statement is the module-level
        EXISTING_ROWS_SQL, built once at import; the model name binds as %s.
        """
        cur.execute(EXISTING_ROWS_SQL, (name,))
        return [dict(zip(EXISTING_COLUMNS, row)) for row in cur.fetchall()]

    @staticmethod
    def _push_one(cur, cfg: dict) -> dict:
        name = str(cfg.get("name", "")).strip()
        result = {"name": name, "version": 0, "status": "", "detail": "", "bumped": False}

        if not name or not cfg.get("image"):
            result["status"] = "error"
            result["detail"] = "missing required fields: name and image are required"
            return result

        plan = plan_push(AioliDB._existing_rows(cur, name), cfg)
        result.update(
            version=plan["version"],
            status=plan["status"],
            detail=plan["detail"],
            bumped=plan["bumped"],
        )
        if plan["status"] == "skipped":
            return result

        values = []
        for col in COLUMNS:
            if col == "version":
                # MLIS owns the sequence; the config's own version is ignored.
                values.append(plan["version"])
                continue
            val = cfg.get(col)
            if col in JSONB_COLUMNS:
                values.append(Json(val if val is not None else {}))
            elif col in BOOL_COLUMNS:
                values.append(bool(val))
            elif col == "project":
                values.append(val if val is not None else "")
            elif val is None:
                values.append(None)
            else:
                values.append(val)

        # The INSERT text is the module-level INSERT_PACKAGED_MODEL_SQL (built
        # once at import from COLUMNS); every value binds as %s.
        cur.execute(INSERT_PACKAGED_MODEL_SQL, values)
        row = cur.fetchone()
        detail = f"id={row[0]}" if row else "inserted"
        if plan["detail"]:
            detail = f"{detail} - {plan['detail']}"
        result["detail"] = detail
        return result
