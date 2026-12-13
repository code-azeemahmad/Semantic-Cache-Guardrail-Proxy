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

    @staticmethod
    async def full(timeout_s: float = 10.0) -> tuple[AdmissionLimiter, Slot, asyncio.Future[Slot]]:
        """One slot busy and the one waiting place taken (max_inflight=1, max_queue=1)."""
        gate = limiter(inflight=1, queue=1, timeout_s=timeout_s)
        slot = await gate.acquire()
        waiter = asyncio.ensure_future(gate.acquire())
        await settle()
        assert gate.queue_full
        return gate, slot, waiter

    async def overloaded(self) -> tuple[AdmissionLimiter, Slot, asyncio.Future[Slot]]:
        """Full, and one more caller refused at the queue itself (step 9): sustained (ADR-020)."""
        gate, slot, waiter = await self.full()
        with pytest.raises(OverloadedError):
            await gate.acquire()
        assert gate.sustained_overload
        return gate, slot, waiter

    @staticmethod
    async def drain(slot: Slot, waiter: asyncio.Future[Slot]) -> None:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        slot.release()

    async def test_a_full_queue_alone_is_not_refused_early(self) -> None:
        # ADR-020: a short spike that only fills the queue (3 places) must not turn every
        # tenant's cache hits into 503s; only sustained overload does
        gate, slot, waiter = await self.full()
        gate.refuse_when_full()
        assert not gate.sustained_overload
        await self.drain(slot, waiter)

    async def test_after_a_refusal_at_the_queue_a_full_queue_is_refused_early(self) -> None:
        from structlog.testing import capture_logs

        gate, slot, waiter = await self.overloaded()
        with capture_logs() as logs, pytest.raises(OverloadedError) as raised:
            gate.refuse_when_full()
        assert raised.value.retry_after_s >= 1
        assert {
            "event": "admission_rejected",
            "admission_reason": "queue_full_early",
        }.items() <= logs[0].items()
        assert (gate.inflight, gate.waiting) == (1, 1)  # refusing changes nothing
        await self.drain(slot, waiter)

    async def test_it_stays_armed_for_as_long_as_the_queue_stays_full(self) -> None:
        # no timer (reliability review): an event-loop stall must not disarm it and let the
        # buffered backlog through auth at once while the queue is still full
        gate, slot, waiter = await self.overloaded()
        for _ in range(50):
            with pytest.raises(OverloadedError):
                gate.refuse_when_full()
        await self.drain(slot, waiter)

    async def test_a_check_that_finds_room_disarms_it(self) -> None:
        gate, slot, waiter = await self.overloaded()
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        gate.refuse_when_full()  # room: passes, and the overload is over
        assert not gate.sustained_overload
        refill = asyncio.ensure_future(gate.acquire())
        await settle()
        assert gate.queue_full
        gate.refuse_when_full()  # full again, but nobody was refused at the queue since
        await self.drain(slot, refill)

    async def test_a_new_refusal_at_the_queue_arms_it_again(self) -> None:
        gate, slot, waiter = await self.overloaded()
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        gate.refuse_when_full()
        refill = asyncio.ensure_future(gate.acquire())
        await settle()
        with pytest.raises(OverloadedError):
            await gate.acquire()
        with pytest.raises(OverloadedError):
            gate.refuse_when_full()
        await self.drain(slot, refill)

    async def test_a_queue_timeout_does_not_arm_it(self) -> None:
        gate, slot, waiter = await self.full(timeout_s=0.01)
        with pytest.raises(OverloadedError):
            await waiter  # timed out in the queue: the model is slow, not overloaded
        refill = asyncio.ensure_future(gate.acquire())
        await settle()
        assert gate.queue_full and not gate.sustained_overload
        gate.refuse_when_full()
        await self.drain(slot, refill)

    async def test_a_waiter_cancelled_while_queued_does_not_arm_it(self) -> None:
        gate, slot, waiter = await self.full()
        waiter.cancel()  # the client disconnected while queued
        await asyncio.gather(waiter, return_exceptions=True)
        assert not gate.sustained_overload
        slot.release()

    async def test_arming_is_logged_once_per_overload(self) -> None:
        from structlog.testing import capture_logs

        gate, slot, waiter = await self.full()
        with capture_logs() as logs:
            for _ in range(3):
                with pytest.raises(OverloadedError):
                    await gate.acquire()
        assert [e["event"] for e in logs].count("admission_overload_started") == 1
        await self.drain(slot, waiter)

    def test_refuse_when_full_with_room_does_nothing(self) -> None:
        limiter(inflight=1, queue=1).refuse_when_full()
