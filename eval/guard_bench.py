"""Input-guardrail latency benchmark (T3.8, Phase 3 exit: guardrail p95 < 80 ms).

Times `GuardRunner.run` (everything design step 5 does: length, PII on the detector thread,
injection, banned patterns, redaction) with the real `SPACY_MODEL` detector and the default
settings (300 ms budget, `PII_QUEUE_MAX` 24, one tenant at most half). Prompts are the T3.6
table, so one dataset defines both recall and latency.

    cd proxy && PYTHONPATH=. .venv/bin/python ../eval/guard_bench.py [--rounds 10]

Scenarios:
  serial      each table prompt once per round, one at a time (the exit number)
  sizes       one prompt padded to ~1k / ~4k / ~12k characters (the length guard's limit)
  burst-N     N requests started at once from N tenants, repeated; latency and sheds
  burst-N-1t  the same from one tenant: the rate-limit burst (10) and one over the share
  share       tenant A floods with 2 x PII_QUEUE_MAX maximum-size requests in flight while
              tenant B sends short prompts one at a time: B's latency and sheds (ADR-013)
  no-share    the same with the per-tenant share switched off (ADR-010's shared cap alone)
"""

import argparse
import asyncio
import statistics
import time
from collections.abc import Awaitable, Callable

from gateway.api.errors import GatewayError
from gateway.api.schemas import ChatCompletionRequest
from gateway.auth.tenant_state import TenantPolicy
from gateway.config import Settings
from gateway.guardrails.pii import shared_pii_detector
from gateway.guardrails.runner import GuardOutcome, GuardRunner, raise_if_blocked
from gateway.logs import configure_logging
from tests.fakes.auth import DEFAULT_POLICY
from tests.unit.guardrails.test_guard_table import ROWS

TARGET_P95_MS = 80.0
REJECTED: dict[str, int] = {}  # error code -> count, over the whole run
POLICY: TenantPolicy = DEFAULT_POLICY.model_copy(
    update={"banned_patterns": ("internal codename \\w+", "acme-\\d+")}
)
FILLER = "Please review the following paragraph for clarity and tone. "


def request(content: str, **extra: object) -> ChatCompletionRequest:
    return ChatCompletionRequest.model_validate(
        {
            "model": "m",
            "messages": [
                {"role": "system", "content": "You are a helpful assistant."},
                {"role": "user", "content": content},
            ],
            **extra,
        }
    )


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def report(name: str, ms: list[float], shed: int = 0) -> None:
    if not ms:
        print(f"{name:<12} n=0 shed={shed}")
        return
    print(
        f"{name:<12} n={len(ms):<4} p50={statistics.median(ms):6.1f}  p95={pct(ms, 0.95):6.1f}"
        f"  p99={pct(ms, 0.99):6.1f}  max={max(ms):6.1f} ms  shed={shed}"
    )


async def timed(call: Callable[[], Awaitable[GuardOutcome]]) -> float | None:
    """Milliseconds, or None when the request was shed or failed closed (503). The workloads
    contain nothing a guard should block; a 4xx means the benchmark itself is wrong."""
    began = time.perf_counter()
    try:
        raise_if_blocked(await call())
    except GatewayError as exc:
        if exc.status_code != 503:
            raise
        REJECTED[exc.code] = REJECTED.get(exc.code, 0) + 1
        return None
    finally:
        await asyncio.sleep(0)  # a block returns without awaiting: let other tasks run
    return (time.perf_counter() - began) * 1000


async def serial(runner: GuardRunner, rounds: int) -> list[float]:
    requests = [request(row.text) for row in ROWS]
    times = []
    for _ in range(rounds):
        for req in requests:
            ms = await timed(lambda req=req: runner.run(req, POLICY, tenant="serial"))
            times.append(
                ms if ms is not None else float("inf")
            )  # a 503 counts as slowest
    return times


async def sizes(runner: GuardRunner, rounds: int) -> None:
    for chars in (
        1_000,
        4_000,
        11_000,
    ):  # 11k: close to the length guard's ~11.9k limit
        text = (FILLER * (chars // len(FILLER) + 1))[
            :chars
        ] + " mail jane.doe@example.org"
        req = request(text)
        times = [
            await timed(lambda req=req: runner.run(req, POLICY, tenant="sizes"))
            for _ in range(rounds)
        ]
        report(
            f"size-{chars // 1000}k",
            [t for t in times if t is not None],
            times.count(None),
        )


async def burst(
    runner: GuardRunner, size: int, rounds: int, one_tenant: bool = False
) -> None:
    """`size` requests started at once, each from its own tenant (or all from one)."""
    times: list[float] = []
    shed = 0
    for i in range(rounds):
        reqs = [request(ROWS[(i * size + j) % len(ROWS)].text) for j in range(size)]
        results = await asyncio.gather(
            *(
                timed(
                    lambda r=r, j=j: runner.run(
                        r, POLICY, tenant="one" if one_tenant else f"t{j}"
                    )
                )
                for j, r in enumerate(reqs)
            )
        )
        times += [t for t in results if t is not None]
        shed += sum(t is None for t in results)
    report(f"burst-{size}{'-1t' if one_tenant else ''}", times, shed)


async def neighbour(
    runner: GuardRunner, noisy_tasks: int, victims: int, label: str
) -> None:
    big = (FILLER * 200)[:11_500] + " call 212-555-0187"
    # the largest request the guards admit: ~11.5k message characters + ~15.9k of extras
    heavy = request(
        big,
        stop=["x" * 4_000],
        response_format={"type": "json_object", "d": "y" * 11_900},
    )
    stop = asyncio.Event()
    noisy_done = noisy_shed = 0

    async def noisy() -> None:
        nonlocal noisy_done, noisy_shed
        while not stop.is_set():
            noisy_done += 1
            if await timed(lambda: runner.run(heavy, POLICY, tenant="noisy")) is None:
                noisy_shed += 1
                await asyncio.sleep(0.01)

    tasks = [asyncio.create_task(noisy()) for _ in range(noisy_tasks)]
    await asyncio.sleep(0.2)
    times: list[float] = []
    shed = 0
    victim = request("How do I reverse a list in Python?")
    for _ in range(victims):
        ms = await timed(lambda: runner.run(victim, POLICY, tenant="quiet"))
        if ms is None:
            shed += 1
        else:
            times.append(ms)
        await asyncio.sleep(0.02)
    stop.set()
    await asyncio.gather(*tasks)
    report(f"{label}-B", times, shed)
    print(
        f"{label + '-A':<12} tasks={noisy_tasks} requests={noisy_done} shed={noisy_shed}"
    )


async def main(rounds: int) -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    configure_logging(Settings(_env_file=None, log_level="ERROR"))  # type: ignore[call-arg]
    began = time.perf_counter()
    detector = shared_pii_detector(settings.spacy_model)
    print(
        f"detector {settings.spacy_model} loaded in {time.perf_counter() - began:.1f} s"
    )
    runner = GuardRunner(
        detector,
        timeout_s=settings.guard_timeout_ms / 1000,
        max_queued=settings.pii_queue_max,
    )

    times = await serial(runner, rounds)
    report("serial", times)
    await sizes(runner, rounds)
    for size in (4, 8, 16):
        await burst(runner, size, rounds)
    burst_limit = DEFAULT_POLICY.burst  # the rate limiter admits this many at once
    await burst(
        runner, burst_limit, rounds, one_tenant=True
    )  # must not be shed (ADR-013)
    await burst(
        runner, settings.pii_queue_max // 2 + 1, rounds, one_tenant=True
    )  # 1 over share

    # Noisy neighbour: tenant A keeps twice the whole queue busy with maximum-size requests.
    flood = 2 * settings.pii_queue_max
    await neighbour(runner, flood, victims=50, label="share")
    unfair = GuardRunner(
        detector,
        timeout_s=settings.guard_timeout_ms / 1000,
        max_queued=settings.pii_queue_max,
    )
    unfair._tenant_share = (
        settings.pii_queue_max
    )  # contrast: the shared cap alone (ADR-010)
    await neighbour(unfair, flood, victims=50, label="no-share")

    print(f"rejections by code: {REJECTED or 'none'}")
    verdict = "PASS" if pct(times, 0.95) < TARGET_P95_MS else "FAIL"
    print(
        f"exit: serial p95 {pct(times, 0.95):.1f} ms < {TARGET_P95_MS:.0f} ms: {verdict}"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rounds", type=int, default=10)
    asyncio.run(main(parser.parse_args().rounds))
