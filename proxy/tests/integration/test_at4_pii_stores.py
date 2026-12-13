"""T9.3 (docs/testing.md AT-4, the store half): raw PII never reaches Redis, Qdrant or Postgres.

The gateway runs with its real lifespan (Postgres, Redis and Qdrant containers, the real
Presidio/spaCy detector) in front of the mock Ollama. Every PII value of the T3.6 table is sent
under each `pii_mode` (off, flag, redact, block), streamed and not; then answers that carry PII
are returned for clean prompts, in streaming and buffered output mode. Afterwards every Redis
key and value, every Qdrant payload and every row of every Postgres table is scanned for each
value as written, lowercased and as bare digits (the same matcher as the log half,
`tests/unit/test_pii_never_logged.py`).

Positive controls, so an empty scan means "no PII" and not "nothing stored": a clean prompt per
scanning tenant must be written to L1 and L2 and found by the scan, the `off` tenant's PII
prompts must land in L1 (a digest key) and nothing of it in L2 (ADR-015), and the request log
must hold a row for every request.
"""

import asyncio
import time
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.fakes.mock_ollama import Script
from tests.integration.test_phase5_isolation import (
    AT3_GUARD_TIMEOUT_MS,
    AT3_L2_TIMEOUT_MS,
    Stack,
    Tenant,
    chat,
    running,
)
from tests.unit.guardrails.test_guard_table import PII_ROWS
from tests.unit.test_pii_never_logged import leaks

pytestmark = [
    pytest.mark.integration,
    pytest.mark.filterwarnings("ignore::DeprecationWarning"),
]

CLEAN_PROMPT = "What is the capital of France?"
CLEAN_ANSWER = ("Paris is ", "the capital ", "of France.")
LOG_WAIT_S = 15.0  # the request log flushes every 2 s (INTERVAL_S)
WRITE_WAIT_S = 10.0
# Output PII: an answer that carries values of the table (one per kind the detector covers).
PII_ANSWER = (
    "Write to billing@example.com ",
    "or call 415-555-0134, ",
    "card 4111 1111 1111 1111.",
)


async def send(stack: Stack, tenant: Tenant, content: str, *, stream: bool) -> httpx.Response:
    return await stack.http.post(
        "/v1/chat/completions", json=chat(content, stream=stream), headers=tenant.auth
    )


async def redis_dump(stack: Stack) -> list[str]:
    """Every key and every value, whatever the type (decode_responses is on)."""
    found: list[str] = []
    async for key in stack.redis.scan_iter(match="*"):
        found.append(key)
        kind = await stack.redis.type(key)
        if kind == "string":
            found.append(str(await stack.redis.get(key)))
        elif kind == "hash":
            found.extend(f"{k!s}={v!s}" for k, v in (await stack.redis.hgetall(key)).items())
        elif kind == "list":
            found.extend(str(item) for item in await stack.redis.lrange(key, 0, -1))
        elif kind == "set":
            found.extend(str(item) for item in await stack.redis.smembers(key))
        elif kind == "zset":
            found.extend(str(item) for item in await stack.redis.zrange(key, 0, -1))
        elif kind == "stream":
            found.extend(repr(entry) for entry in await stack.redis.xrange(key) or [])
        else:
            pytest.fail(f"unscanned Redis type {kind!s} at {key!s}")
    return found


async def postgres_dump(engine: AsyncEngine) -> dict[str, list[str]]:
    """Every row of every table in the public schema, as JSON text."""
    async with engine.connect() as conn:
        tables = (
            await conn.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
                )
            )
        ).scalars()
        dump: dict[str, list[str]] = {}
        for table in list(tables):
            quoted = '"' + table.replace('"', '""') + '"'
            rows = await conn.execute(text(f"SELECT row_to_json(t)::text FROM {quoted} t"))  # noqa: S608 - names from the catalog
            dump[table] = list(rows.scalars())
    return dump


async def request_log_rows(engine: AsyncEngine, tenants: list[Tenant]) -> int:
    async with engine.connect() as conn:
        result = await conn.execute(
            text("SELECT count(*) FROM requests WHERE tenant_id::text = ANY(:ids)"),
            {"ids": [t.id for t in tenants]},
        )
        return int(result.scalar_one())


def leaked(values: list[str]) -> list[str]:
    """Scanned value by value: the bare-digit form of one huge dump could match by chance."""
    return sorted({hit for value in values for hit in leaks(value)})


@pytest.fixture
async def at4_stack(
    engine: AsyncEngine, database_url: str, redis_url: str, qdrant_url: str
) -> AsyncIterator[Stack]:
    # The same raised budgets as AT-3: under host load a guard scan past 300 ms or an L2 lookup
    # past 250 ms would drop the positive-control writes; neither budget is what AT-4 tests.
    async with running(
        database_url,
        redis_url,
        qdrant_url,
        script=Script(chunks=CLEAN_ANSWER),
        l2_timeout_ms=AT3_L2_TIMEOUT_MS,
        guard_timeout_ms=AT3_GUARD_TIMEOUT_MS,
    ) as started:
        yield started


async def test_at4_no_raw_pii_in_redis_qdrant_or_postgres(
    at4_stack: Stack, engine: AsyncEngine
) -> None:
    stack = at4_stack
    modes = ("off", "flag", "redact", "block")
    tenants = {mode: await stack.tenant(f"at4-{mode}", pii_mode=mode) for mode in modes}
    buffered = await stack.tenant("at4-redact-buffered", pii_mode="redact", output_mode="buffered")
    everyone = [*tenants.values(), buffered]
    sent = 0

    # 1. PII prompts under each mode, streamed and not.
    for mode, tenant in tenants.items():
        before = len(stack.mock.chat_requests)
        for index, row in enumerate(PII_ROWS):
            response = await send(stack, tenant, row.text, stream=index % 2 == 0)
            sent += 1
            expected = 403 if mode == "block" else 200
            assert response.status_code == expected, (mode, response.status_code)
            assert leaks(response.text) == []  # no echo in blocks; the answer is clean
        to_model = repr(stack.mock.chat_requests[before:])
        if mode == "redact":
            assert leaks(to_model) == []  # AT-4: the model receives placeholders only
            assert "<EMAIL_ADDRESS>" in to_model
        if mode == "block":
            assert stack.mock.chat_requests[before:] == []

    # 2. Clean prompts per tenant: cached in L1 and L2, the positive control for the scan.
    for tenant in everyone:
        response = await send(stack, tenant, CLEAN_PROMPT, stream=False)
        sent += 1
        assert response.status_code == 200, response.text
    scanned = [tenant for tenant in everyone if tenant is not tenants["off"]]
    for tenant in scanned:
        await stack.wait_for(tenant, l1=1, l2=1)
    # `off` scans nothing: its prompts are cacheable in L1 (a digest key) but never written to
    # L2, whose payload holds the text (ADR-015). Prompts flagged as injections are not counted.
    await stack.wait_for(tenants["off"], l1=1 + sum(not row.injection for row in PII_ROWS), l2=0)

    # 3. Answers carrying PII for (other) clean prompts: never cached, whatever the output mode.
    stack.mock.script = Script(chunks=PII_ANSWER)
    for tenant in [tenants["flag"], tenants["redact"], buffered]:
        for stream in (False, True):
            response = await send(stack, tenant, f"Who handles billing, {stream}?", stream=stream)
            sent += 1
            assert response.status_code == 200, response.text
            if tenant is buffered and not stream:
                assert leaks(response.text) == []  # buffered + redact redacts before delivery

    # 4. The request log has every row (written in the background).
    deadline = time.monotonic() + LOG_WAIT_S
    while (rows := await request_log_rows(engine, everyone)) < sent:
        assert time.monotonic() < deadline, f"request log rows {rows} of {sent}"
        await asyncio.sleep(0.25)
    await asyncio.sleep(0.5)  # let the PII-answer writes that must not happen have their chance

    # 5. Scan the stores.
    redis_values = await redis_dump(stack)
    payloads = [repr(p) for p in await stack.payloads()]
    tables = await postgres_dump(engine)
    assert any("Paris is the capital of France." in v for v in redis_values)  # control: L1
    assert sum(CLEAN_PROMPT in p for p in payloads) == len(scanned)  # control: L2
    assert not [p for p in payloads if tenants["off"].id in p]  # ADR-015
    assert len(tables["requests"]) >= sent  # control: Postgres
    assert leaked(redis_values) == [], "raw PII in Redis"
    assert leaked(payloads) == [], "raw PII in Qdrant"
    for table, rows_json in tables.items():
        assert leaked(rows_json) == [], f"raw PII in Postgres table {table}"
    # The embedding model gets only what L2 stores: never a raw value either.
    assert leaks(repr(stack.mock.embed_requests)) == []
