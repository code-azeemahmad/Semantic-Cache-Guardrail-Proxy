"""Operator CLIs behind scripts/seed.py and scripts/create_key.py (docs/runbook.md section 2).

They write to Postgres directly, like the admin API (same repo functions, same name rules).
No Redis write is needed: a new tenant or key has no cache entry yet. create_key prints the
plaintext key alone on stdout, once; everything else goes to stderr. Every message is fixed
text: exception text can hold the database URL and its password, so it is never printed.
"""

import argparse
import asyncio
import sys
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import TextIO

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.api.admin_schemas import MAX_KEY_NAME, KeyCreate, TenantCreate
from gateway.auth.keys import generate_key
from gateway.config import Settings
from gateway.db import repo
from gateway.db.session import build_engine, build_sessionmaker

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
DEFAULT_TENANT = "demo"
DEFAULT_KEY_NAME = "cli"
DATABASE_UNAVAILABLE = (
    "database unavailable or DATABASE_URL not usable (expected postgresql+asyncpg://...)"
)


class CliError(Exception):
    """A fixed message for the operator, with an exit code."""

    def __init__(self, message: str, code: int = EXIT_FAILED) -> None:
        super().__init__(message)
        self.code = code


class UnknownTenantError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class SeededTenant:
    tenant_id: uuid.UUID
    created: bool


@dataclass(frozen=True, slots=True)
class NewKey:
    key_id: uuid.UUID
    prefix: str
    plaintext: str = field(repr=False)


async def seed_tenant(sessions: async_sessionmaker[AsyncSession], name: str) -> SeededTenant:
    """Create the tenant with its default policy, or report the existing one (idempotent,
    and safe against a concurrent seed: the unique name decides)."""
    async with sessions() as session:
        try:
            tenant = await repo.create_tenant_with_policy(session, name)
            return SeededTenant(tenant.id, created=True)
        except repo.DuplicateNameError:
            pass
    async with sessions() as session:
        existing = await repo.find_tenant_by_name(session, name)
        if existing is None:  # deleted between the two calls
            raise CliError("tenant changed during seeding; run again")
        if await repo.get_policy(session, existing.id) is None:  # inserted outside the API
            raise CliError(
                "tenant exists without a policy; its keys are rejected until one is added"
            )
    return SeededTenant(existing.id, created=False)


async def issue_key(
    sessions: async_sessionmaker[AsyncSession], pepper: str, tenant: str, key_name: str
) -> NewKey:
    issued = generate_key(pepper)
    async with sessions() as session:
        found = await repo.find_tenant_by_name(session, tenant)
        if found is None:
            raise UnknownTenantError
        key = await repo.create_api_key(session, found.id, key_name, issued.key_hash, issued.prefix)
    if key is None:  # tenant deleted in between
        raise UnknownTenantError
    return NewKey(key.id, key.prefix, issued.plaintext)


def _tenant_name(name: str) -> str:
    try:
        return TenantCreate(name=name).name
    except ValidationError:
        raise CliError("tenant name has an unsupported format", EXIT_USAGE) from None


def _key_name(name: str) -> str:
    try:
        return KeyCreate(name=name).name
    except ValidationError:
        raise CliError(f"key name must be 1-{MAX_KEY_NAME} characters", EXIT_USAGE) from None


def _database_url(settings: Settings) -> str:
    if settings.database_url is None:
        raise CliError("DATABASE_URL is not set")
    return settings.database_url.get_secret_value()


def _pepper(settings: Settings) -> str:
    if settings.api_key_pepper is None:
        raise CliError("API_KEY_PEPPER is not set")
    return settings.api_key_pepper.get_secret_value()


async def _with_sessions[T](
    database_url: str, work: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]]
) -> T:
    """Any driver or URL failure becomes fixed text: library messages (which can quote the
    URL) never reach the terminal, whatever their class (e.g. a missing driver for
    `postgresql://`, `?sslmode=` rejected by asyncpg, a port out of range)."""
    try:
        engine = build_engine(database_url)
    except Exception:  # noqa: BLE001 - fixed text by design, see docstring
        raise CliError("DATABASE_URL is invalid") from None
    try:
        return await work(build_sessionmaker(engine))
    except (CliError, UnknownTenantError):
        raise
    except Exception:  # noqa: BLE001 - fixed text by design, see docstring
        raise CliError(DATABASE_UNAVAILABLE) from None
    finally:
        try:
            await engine.dispose()
        except Exception:  # noqa: BLE001, S110 - nothing useful to report after the result
            pass


def _load_settings(settings: Settings | None) -> Settings:
    if settings is not None:
        return settings
    try:
        return Settings()
    except ValidationError as exc:  # field names only; values are hidden by the settings
        fields = sorted({str(error["loc"][0]).upper() for error in exc.errors() if error["loc"]})
        raise CliError(f"invalid configuration: {', '.join(fields)}") from None


def seed_main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    parser = argparse.ArgumentParser(
        prog="seed.py", description="Create a tenant with the default policy (idempotent)."
    )
    parser.add_argument("--name", default=DEFAULT_TENANT, help="tenant name (default: demo)")
    args = parser.parse_args(argv)
    try:
        name = _tenant_name(args.name)
        database_url = _database_url(_load_settings(settings))
        seeded = asyncio.run(
            _with_sessions(database_url, lambda sessions: seed_tenant(sessions, name))
        )
    except CliError as exc:
        print(f"error: {exc}", file=err)
        return exc.code
    verb = "created tenant" if seeded.created else "tenant"
    suffix = "" if seeded.created else " already exists"
    print(f"{verb} {name}{suffix} {seeded.tenant_id}", file=out)
    return EXIT_OK


def create_key_main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    parser = argparse.ArgumentParser(
        prog="create_key.py",
        description="Issue an API key for a tenant. The key is printed once, alone on stdout.",
    )
    parser.add_argument("--tenant", required=True, help="tenant name")
    parser.add_argument("--name", default=DEFAULT_KEY_NAME, help="key label (default: cli)")
    args = parser.parse_args(argv)
    try:
        tenant = _tenant_name(args.tenant)
        key_name = _key_name(args.name)
        cfg = _load_settings(settings)
        pepper, database_url = _pepper(cfg), _database_url(cfg)
        try:
            key = asyncio.run(
                _with_sessions(
                    database_url, lambda sessions: issue_key(sessions, pepper, tenant, key_name)
                )
            )
        except UnknownTenantError:
            raise CliError("no tenant with that name") from None
    except CliError as exc:
        print(f"error: {exc}", file=err)
        return exc.code
    try:
        print(key.plaintext, file=out, flush=True)
    except OSError:  # e.g. closed pipe or full disk: the key exists but nobody saw it
        print(
            f"error: key {key.key_id} was created but could not be printed; "
            "revoke it (DELETE /admin/keys/{key_id}) and run again",
            file=err,
        )
        return EXIT_FAILED
    print(
        f"created key {key.key_id} ({key.prefix}...) for tenant {tenant}; "
        "the full key is shown once and cannot be recovered",
        file=err,
    )
    return EXIT_OK
