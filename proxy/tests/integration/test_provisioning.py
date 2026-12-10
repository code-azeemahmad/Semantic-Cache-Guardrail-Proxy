"""scripts/seed.py and scripts/create_key.py against a migrated Postgres 16 (testcontainers):
idempotent seed, a key that authenticates, unknown tenants, the key shown once on stdout."""

import asyncio
import io
import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from gateway.auth.key_directory import PostgresKeyDirectory
from gateway.auth.keys import KEY_LENGTH, hash_key, is_well_formed
from gateway.config import Settings
from gateway.db.session import build_engine, build_sessionmaker
from gateway.provisioning import EXIT_FAILED, EXIT_OK, create_key_main, seed_main
from tests.fakes.auth import TEST_PEPPER

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[3]


def settings(database_url: str) -> Settings:
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        database_url=database_url,  # type: ignore[arg-type]
        api_key_pepper=TEST_PEPPER,  # type: ignore[arg-type]
    )


async def run(main: object, argv: list[str], database_url: str) -> tuple[int, str, str]:
    """In a thread: the CLIs call asyncio.run, which needs a thread without a running loop."""
    out, err = io.StringIO(), io.StringIO()
    code: int = await asyncio.to_thread(
        main,  # type: ignore[arg-type]
        argv,
        settings=settings(database_url),
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


COUNTS = {
    "tenants": text("SELECT count(*) FROM tenants"),
    "policies": text("SELECT count(*) FROM policies"),
    "api_keys": text("SELECT count(*) FROM api_keys"),
}


async def count(engine: AsyncEngine, table: str) -> int:
    async with engine.connect() as conn:
        return int((await conn.execute(COUNTS[table])).scalar_one())


async def script(name: str, *args: str, env: dict[str, str]) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(REPO / "scripts" / name),
        *args,
        env=env,
        cwd=REPO / "proxy" / "tests",  # no .env here
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
    assert proc.returncode is not None
    return proc.returncode, out.decode(), err.decode()


async def test_seed_creates_demo_with_its_policy_once(
    engine: AsyncEngine, database_url: str
) -> None:
    first = await run(seed_main, [], database_url)
    second = await run(seed_main, [], database_url)

    assert first[0] == second[0] == EXIT_OK
    assert first[1].startswith("created tenant demo ") and second[1].startswith(
        "tenant demo already exists "
    )
    assert first[1].split()[-1] == second[1].split()[-1]  # same tenant id
    assert (await count(engine, "tenants"), await count(engine, "policies")) == (1, 1)


async def test_seed_accepts_another_name(engine: AsyncEngine, database_url: str) -> None:
    code, out, _ = await run(seed_main, ["--name", "eval"], database_url)
    assert code == EXIT_OK and out.startswith("created tenant eval ")


async def test_created_key_is_printed_once_and_resolves_to_its_tenant(
    engine: AsyncEngine, database_url: str
) -> None:
    await run(seed_main, [], database_url)
    code, out, err = await run(
        create_key_main, ["--tenant", "demo", "--name", "laptop"], database_url
    )

    key = out.strip()
    assert code == EXIT_OK and out == f"{key}\n"  # stdout is the key alone
    assert len(key) == KEY_LENGTH and is_well_formed(key)
    assert key not in err and key[:8] in err and "shown once" in err
    async with engine.connect() as conn:
        tenant_id, stored_hash, prefix, name = (
            await conn.execute(
                text(
                    "SELECT k.tenant_id, k.key_hash, k.prefix, k.name FROM api_keys k"
                    " JOIN tenants t ON t.id = k.tenant_id WHERE t.name = 'demo'"
                )
            )
        ).one()
    assert (stored_hash, prefix, name) == (hash_key(key, TEST_PEPPER), key[:8], "laptop")
    directory_engine = build_engine(database_url)
    try:
        record = await PostgresKeyDirectory(build_sessionmaker(directory_engine)).find(stored_hash)
    finally:
        await directory_engine.dispose()
    assert record is not None and record.tenant_id == tenant_id and not record.revoked


async def test_unknown_tenant_fails_and_creates_nothing(
    engine: AsyncEngine, database_url: str
) -> None:
    code, out, err = await run(create_key_main, ["--tenant", "nobody"], database_url)

    assert (code, out, err) == (EXIT_FAILED, "", "error: no tenant with that name\n")
    assert await count(engine, "api_keys") == 0


async def test_scripts_run_from_the_repo_root(engine: AsyncEngine, database_url: str) -> None:
    """The README commands, as files: env vars only, no .env read (cwd has none)."""
    env = {
        "PATH": os.environ["PATH"],
        "DATABASE_URL": database_url,
        "API_KEY_PEPPER": TEST_PEPPER,
    }
    seed = await script("seed.py", env=env)
    key = await script("create_key.py", "--tenant", "demo", env=env)

    assert seed[0] == 0, seed[2]
    assert key[0] == 0, key[2]
    plaintext = key[1].strip()
    assert is_well_formed(plaintext) and key[1] == f"{plaintext}\n"  # stdout: the key alone
    for output in (seed[1], seed[2], key[2]):
        for secret in (database_url, TEST_PEPPER, plaintext, "Traceback"):
            assert secret not in output


async def test_concurrent_seeds_create_one_tenant_and_one_policy(
    engine: AsyncEngine, database_url: str
) -> None:
    results = await asyncio.gather(*(run(seed_main, [], database_url) for _ in range(4)))

    assert [code for code, _, _ in results] == [EXIT_OK] * 4
    assert sum(out.startswith("created tenant demo ") for _, out, _ in results) == 1
    assert (await count(engine, "tenants"), await count(engine, "policies")) == (1, 1)


async def test_seed_reports_an_existing_tenant_without_a_policy(
    engine: AsyncEngine, database_url: str
) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO tenants (name) VALUES ('demo')"))

    code, out, err = await run(seed_main, [], database_url)

    assert (code, out) == (EXIT_FAILED, "")
    assert err.startswith("error: tenant exists without a policy")
