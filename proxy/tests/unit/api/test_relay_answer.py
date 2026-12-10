"""What a finished Relay knows for the cache write (design step 13): the full answer, the
finish reason, and whether the stream really completed with `[DONE]`."""

from typing import Any

from gateway.api.relay import Relay
from gateway.api.schemas import ChatCompletionRequest
from gateway.api.sse import DONE
from gateway.api.upstream import to_gateway_error
from gateway.providers.base import ProviderStreamError
from tests.unit.api.fake_provider import FakeProvider, chunk, usage_chunk

BODY = ChatCompletionRequest.model_validate(
    {"model": "default", "messages": [{"role": "user", "content": "hi"}], "stream": True}
)


async def drain(script: list[Any]) -> tuple[Relay, list[str]]:
    provider = FakeProvider(script=script)
    relay = Relay(provider.stream_chat(BODY, "m"), to_gateway_error)
    await relay.wait_first(1.0)
    events = [e async for e in relay.events(BODY, "chatcmpl-x", "m", None, 1.0)]
    return relay, events


async def test_a_complete_stream_records_answer_finish_reason_and_completion() -> None:
    relay, events = await drain([chunk("Hel"), chunk("lo", finish="stop"), usage_chunk()])

    assert events[-1] == DONE
    assert relay.answer == "Hello"
    assert relay.finish_reason == "stop"
    assert relay.completed is True


async def test_a_length_cut_records_its_finish_reason() -> None:
    relay, _ = await drain([chunk("Hel", finish="length")])

    assert relay.finish_reason == "length"
    assert relay.completed is True


async def test_an_error_mid_stream_is_not_completed() -> None:
    relay, events = await drain([chunk("Hel"), ProviderStreamError("boom")])

    assert events[-1] != DONE
    assert relay.answer == "Hel"
    assert relay.completed is False
    assert relay.finished is True  # the error event ended it


async def test_a_stream_closed_before_done_is_not_completed() -> None:
    provider = FakeProvider(script=[chunk("Hel"), chunk("lo", finish="stop")])
    relay = Relay(provider.stream_chat(BODY, "m"), to_gateway_error)
    await relay.wait_first(1.0)
    events = relay.events(BODY, "chatcmpl-x", "m", None, 1.0)

    async for event in events:
        if event == DONE:
            break  # the client stops reading at [DONE]: the generator is closed there
    await events.aclose()

    assert relay.completed is False


async def test_a_fresh_relay_has_no_answer_and_no_client_gone() -> None:
    provider = FakeProvider()
    relay = Relay(provider.stream_chat(BODY, "m"), to_gateway_error)

    assert relay.answer == ""
    assert relay.finish_reason is None
    assert relay.completed is False
    assert relay.client_gone is False
    await relay.release()
