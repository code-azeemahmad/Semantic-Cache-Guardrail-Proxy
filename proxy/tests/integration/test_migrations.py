"""Alembic migrations against a real Postgres 16 (testcontainers; skipped without Docker).

Checks the schema as Postgres enforces it: server defaults, CHECK constraints, cascades,
a clean downgrade to base, and no drift between the ORM models and the migrations.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from gateway.auth.keys import generate_key

pytestmark = pytest.mark.integration

POSTGRES_IMAGE = "postgres:16.16"  # same tag as deploy/compose.yaml
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
TABLES = {"tenants", "api_keys", "policies", "requests"}


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    try:
        from testcontainers.community.postgres import PostgresContainer

        container = PostgresContainer(POSTGRES_IMAGE, driver="asyncpg")
        container.start()
    except Exception as exc:  # noqa: BLE001 - any Docker failure means "cannot run here"
        pytest.skip(f"Docker/Postgres unavailable: {type(exc).__name__}")
    try:
        yield container.get_connection_url()
    finally:
        container.stop()


def alembic_config(url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    cfg = alembic_config(database_url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    eng = create_async_engine(database_url)
    try:
        yield eng
    finally:
        await eng.dispose()
        await asyncio.to_thread(command.downgrade, cfg, "base")


async def table_names(eng: AsyncEngine) -> set[str]:
    async with eng.connect() as conn:
        rows = await conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        )
        return {r[0] for r in rows}


async def new_tenant(eng: AsyncEngine, name: str = "acme") -> uuid.UUID:
    async with eng.begin() as conn:
        tenant_id: uuid.UUID = (
            await conn.execute(
                text("INSERT INTO tenants (name) VALUES (:n) RETURNING id"), {"n": name}
            )
        ).scalar_one()
        await conn.execute(text("INSERT INTO policies (tenant_id) VALUES (:t)"), {"t": tenant_id})
    return tenant_id


async def test_upgrade_creates_the_four_tables(engine: AsyncEngine) -> None:
    assert TABLES <= await table_names(engine)


async def test_server_defaults_match_database_md(engine: AsyncEngine) -> None:
    tenant_id = await new_tenant(engine)
    async with engine.connect() as conn:
        tenant = (
            await conn.execute(
                text("SELECT status, cache_ns FROM tenants WHERE id = :t"), {"t": tenant_id}
            )
        ).one()
        policy = (
            (
                await conn.execute(
                    text("SELECT * FROM policies WHERE tenant_id = :t"), {"t": tenant_id}
                )
            )
            .mappings()
            .one()
        )
    assert tuple(tenant) == ("active", 1)
    assert {k: v for k, v in policy.items() if k not in {"tenant_id", "updated_at"}} == {
        "rpm": 60,
        "burst": 10,
        "daily_token_budget": 200000,
        "max_prompt_tokens": 3000,
        "pii_mode": "redact",
        "injection_mode": "flag",
        "banned_patterns": [],
        "cache_enabled": True,
        "semantic_enabled": True,
        "similarity_threshold": 0.90,
        "verify_band": 0.0,
        "max_cache_temperature": 0.3,
        "exact_ttl_seconds": 3600,
        "semantic_ttl_seconds": 86400,
        "output_mode": "streaming",
    }


@pytest.mark.parametrize(
    "assignment",
    [
        "similarity_threshold = 0.4",
        "similarity_threshold = 1.1",
        "pii_mode = 'nope'",
        "injection_mode = 'redact'",
        "output_mode = 'chunked'",
        "rpm = 0",
        "burst = -1",
        "verify_band = -0.1",
    ],
)
async def test_policy_checks_reject_bad_values(engine: AsyncEngine, assignment: str) -> None:
    tenant_id = await new_tenant(engine)
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(
                text(f"UPDATE policies SET {assignment} WHERE tenant_id = :t"),  # noqa: S608 - fixed test literals
                {"t": tenant_id},
            )


async def test_tenant_status_check(engine: AsyncEngine) -> None:
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO tenants (name, status) VALUES ('x', 'deleted')"))


async def test_requests_log_checks_and_defaults(engine: AsyncEngine) -> None:
    row = {
        "rid": uuid.uuid4(),
        "t": uuid.uuid4(),  # no FK: the log may name a tenant that no longer exists
        "k": uuid.uuid4(),
    }
    insert = (
        "INSERT INTO requests (request_id, tenant_id, api_key_id, model_requested, cache_status,"
        " status_code, outcome, stream, latency_ms, queue_wait_ms, tokens_in, tokens_out)"
        " VALUES (:rid, :t, :k, 'm', {cache}, 200, {outcome}, false, 5, 0, 1, 1)"
        " RETURNING id, guardrail_flags"
    )
    async with engine.begin() as conn:
        first = (await conn.execute(text(insert.format(cache="'miss'", outcome="'ok'")), row)).one()
    assert first.guardrail_flags == {}
    bad_flags = insert.replace("tokens_out)", "tokens_out, guardrail_flags)").replace(
        "1, 1)", "1, 1, '[\"matched text\"]')"
    )
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(
                text(bad_flags.format(cache="'miss'", outcome="'ok'")), {**row, "rid": uuid.uuid4()}
            )
    for cache, outcome in (("'stale'", "'ok'"), ("'miss'", "'maybe'")):
        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(
                    text(insert.format(cache=cache, outcome=outcome)),
                    {**row, "rid": uuid.uuid4()},
                )


async def test_deleting_a_tenant_cascades_to_keys_and_policy(engine: AsyncEngine) -> None:
    tenant_id = await new_tenant(engine)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO api_keys (tenant_id, key_hash, prefix, name)"
                " VALUES (:t, :h, 'sk-abcde', 'ci')"
            ),
            {"t": tenant_id, "h": "0" * 64},
        )
        await conn.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": tenant_id})
        keys = (await conn.execute(text("SELECT count(*) FROM api_keys"))).scalar_one()
        policies = (await conn.execute(text("SELECT count(*) FROM policies"))).scalar_one()
    assert (keys, policies) == (0, 0)


async def add_key(
    eng: AsyncEngine, tenant_id: uuid.UUID, key_hash: str, prefix: str = "sk-abcde"
) -> None:
    async with eng.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO api_keys (tenant_id, key_hash, prefix, name) VALUES (:t, :h, :p, 'ci')"
            ),
            {"t": tenant_id, "h": key_hash, "p": prefix},
        )


async def test_a_generated_key_satisfies_the_api_keys_checks(engine: AsyncEngine) -> None:
    issued = generate_key("p" * 32)
    await add_key(engine, await new_tenant(engine), issued.key_hash, issued.prefix)


@pytest.mark.parametrize("bad_prefix", ["sk-abcdef", "sk-abcd", "sk-ab_de", "pk-abcde", ""])
async def test_prefix_must_be_the_8_char_display_prefix(
    engine: AsyncEngine, bad_prefix: str
) -> None:
    tenant_id = await new_tenant(engine)
    with pytest.raises(IntegrityError):
        await add_key(engine, tenant_id, "d" * 64, bad_prefix)


async def test_deleting_one_tenant_leaves_other_tenants_untouched(engine: AsyncEngine) -> None:
    a, b = await new_tenant(engine, "a"), await new_tenant(engine, "b")
    await add_key(engine, a, "a" * 64)
    await add_key(engine, b, "b" * 64)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": a})
        keys = (await conn.execute(text("SELECT tenant_id FROM api_keys"))).scalars().all()
        policies = (await conn.execute(text("SELECT tenant_id FROM policies"))).scalars().all()
    assert (keys, policies) == ([b], [b])


async def test_a_key_hash_belongs_to_exactly_one_tenant(engine: AsyncEngine) -> None:
    a, b = await new_tenant(engine, "a"), await new_tenant(engine, "b")
    await add_key(engine, a, "c" * 64)
    with pytest.raises(IntegrityError):
        await add_key(engine, b, "c" * 64)


@pytest.mark.parametrize("bad_hash", ["C" * 64, "c" * 63, "g" * 64])
async def test_key_hash_must_be_64_lowercase_hex(engine: AsyncEngine, bad_hash: str) -> None:
    tenant_id = await new_tenant(engine)
    with pytest.raises(IntegrityError):
        await add_key(engine, tenant_id, bad_hash)


async def test_cache_namespace_cannot_drop_below_one(engine: AsyncEngine) -> None:
    tenant_id = await new_tenant(engine)
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE tenants SET cache_ns = 0 WHERE id = :t"), {"t": tenant_id}
            )


async def test_downgrade_to_base_and_upgrade_again(database_url: str) -> None:
    cfg = alembic_config(database_url)
    eng = create_async_engine(database_url)
    try:
        await asyncio.to_thread(command.upgrade, cfg, "head")
        await asyncio.to_thread(command.downgrade, cfg, "base")
        assert not (await table_names(eng)) & TABLES
        await asyncio.to_thread(command.upgrade, cfg, "head")
        assert TABLES <= await table_names(eng)
    finally:
        await eng.dispose()
        await asyncio.to_thread(command.downgrade, cfg, "base")


async def test_models_and_migrations_do_not_drift(database_url: str) -> None:
    cfg = alembic_config(database_url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    try:
        # Raises AutogenerateDiffsDetected if models.py and the migrations disagree.
        await asyncio.to_thread(command.check, cfg)
    finally:
        await asyncio.to_thread(command.downgrade, cfg, "base")
