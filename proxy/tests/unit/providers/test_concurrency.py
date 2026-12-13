"""T6.3: admission limiter, `MAX_INFLIGHT` slots plus a bounded wait queue
(`providers/concurrency.py`, docs/design.md step 9)."""

import asyncio

import pytest
from prometheus_client import REGISTRY

from gateway.api.errors import OverloadedError
from gateway.providers.concurrency import AdmissionLimiter, Slot


def limiter(inflight: int = 2, queue: int = 16, timeout_s: float = 10.0) -> AdmissionLimiter:
    return AdmissionLimiter(max_inflight=inflight, max_queue=queue, queue_timeout_s=timeout_s)


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


class TestAdmission:
    async def test_takes_free_slots_without_waiting(self) -> None:
        gate = limiter(inflight=2)
        first, second = await gate.acquire(), await gate.acquire()
        assert (gate.inflight, gate.waiting) == (2, 0)
        first.release()
        second.release()
        assert gate.inflight == 0

    async def test_third_caller_waits_until_a_slot_frees(self) -> None:
        gate = limiter(inflight=2)
        first, _second = await gate.acquire(), await gate.acquire()
        waiter = asyncio.ensure_future(gate.acquire())
        await settle()
        assert not waiter.done()
        assert gate.waiting == 1
        waited = REGISTRY.get_sample_value("queue_wait_seconds_sum") or 0.0
        await asyncio.sleep(0.02)
        first.release()
        slot = await asyncio.wait_for(waiter, 1)
        assert (gate.inflight, gate.waiting) == (2, 0)
        assert (REGISTRY.get_sample_value("queue_wait_seconds_sum") or 0.0) >= waited + 0.02
        slot.release()

    async def test_waiters_are_served_in_arrival_order(self) -> None:
        gate = limiter(inflight=1)
        held = await gate.acquire()
        order: list[int] = []

        async def run(index: int) -> None:
            slot = await gate.acquire()
            order.append(index)
            slot.release()

        tasks = []
        for index in range(5):
            tasks.append(asyncio.ensure_future(run(index)))
            await settle()
        held.release()
        await asyncio.gather(*tasks)
        assert order == [0, 1, 2, 3, 4]

    async def test_release_is_idempotent(self) -> None:
        gate = limiter(inflight=1)
        slot = await gate.acquire()
        slot.release()
        slot.release()
        assert gate.inflight == 0
        again = await gate.acquire()  # a double release must not mint a second slot
        waiter = asyncio.ensure_future(gate.acquire())
        await settle()
        assert not waiter.done()
        again.release()
        (await waiter).release()

    async def test_slot_is_an_async_context_manager(self) -> None:
        gate = limiter(inflight=1)
        async with await gate.acquire():
            assert gate.inflight == 1
        assert gate.inflight == 0


class TestShedding:
    async def test_full_queue_rejects_at_once_with_retry_after(self) -> None:
        gate = limiter(inflight=1, queue=2)
        held = await gate.acquire()
        waiters = [asyncio.ensure_future(gate.acquire()) for _ in range(2)]
        await settle()
        with pytest.raises(OverloadedError) as caught:
            await asyncio.wait_for(gate.acquire(), 0.5)  # rejected, not queued
        assert caught.value.retry_after_s >= 1
        assert gate.waiting == 2
        held.release()
        for waiter in waiters:
            (await waiter).release()

    async def test_thirty_at_once_with_two_slots_and_sixteen_queue(self) -> None:
        gate = limiter(inflight=2, queue=16, timeout_s=10)
        served = rejected = 0

        async def call() -> None:
            nonlocal served, rejected
            try:
                slot = await gate.acquire()
            except OverloadedError:
                rejected += 1
                return
            await asyncio.sleep(0.01)
            slot.release()
            served += 1

        await asyncio.gather(*(call() for _ in range(30)))
        assert (served, rejected) == (18, 12)
        assert (gate.inflight, gate.waiting) == (0, 0)

    async def test_wait_longer_than_the_timeout_is_rejected_and_frees_its_place(self) -> None:
        gate = limiter(inflight=1, queue=1, timeout_s=0.05)
        held = await gate.acquire()
        with pytest.raises(OverloadedError):
            await gate.acquire()
        assert gate.waiting == 0
        held.release()
        (await gate.acquire()).release()  # nothing leaked

    async def test_cancelled_waiter_leaves_the_queue(self) -> None:
        gate = limiter(inflight=1)
        held = await gate.acquire()
        waiter = asyncio.ensure_future(gate.acquire())
        await settle()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert gate.waiting == 0
        held.release()
        assert gate.inflight == 0

    async def test_waiter_cancelled_as_its_slot_frees_does_not_leak_it(self) -> None:
        gate = limiter(inflight=1)
        held = await gate.acquire()
        waiter = asyncio.ensure_future(gate.acquire())
        await settle()
        held.release()
        waiter.cancel()  # the hand-off and the cancel land in the same tick
        try:
            slot = await waiter
        except asyncio.CancelledError:
            pass
        else:
            slot.release()
        assert gate.inflight == 0
        (await asyncio.wait_for(gate.acquire(), 1)).release()


class TestValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [{"inflight": 0}, {"queue": 0}, {"timeout_s": 0.0}, {"timeout_s": -1.0}],
    )
    def test_bad_limits_raise(self, kwargs: dict[str, float]) -> None:
        with pytest.raises(ValueError):
            limiter(**kwargs)  # type: ignore[arg-type]


def test_slot_type_is_exported() -> None:
    assert Slot is not None


class TestRefuseWhenFull:
    """ADR-018: the early check before authentication only reads the counters."""

    async def test_queue_full_only_when_every_slot_and_waiting_place_is_taken(self) -> None:
        gate = limiter(inflight=1, queue=2)
        assert not gate.queue_full
        slot = await gate.acquire()
        assert not gate.queue_full  # the slot is busy, but nobody waits yet
        waiters = [asyncio.ensure_future(gate.acquire()) for _ in range(2)]
        await settle()
        assert gate.waiting == 2 and gate.queue_full
        slot.release()
        await settle()
        assert not gate.queue_full  # one waiter took the slot: a waiting place is free
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)

    async def test_refuse_when_full_raises_overloaded_and_logs_the_early_reason(self) -> None:
        from structlog.testing import capture_logs

        gate = limiter(inflight=1, queue=1)
        slot = await gate.acquire()
        waiter = asyncio.ensure_future(gate.acquire())
        await settle()
        with capture_logs() as logs, pytest.raises(OverloadedError) as raised:
            gate.refuse_when_full()
        assert raised.value.retry_after_s >= 1
        assert {
            "event": "admission_rejected",
            "admission_reason": "queue_full_early",
        }.items() <= logs[0].items()
        assert (gate.inflight, gate.waiting) == (1, 1)  # refusing changes nothing
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        slot.release()

    def test_refuse_when_full_with_room_does_nothing(self) -> None:
        limiter(inflight=1, queue=1).refuse_when_full()
