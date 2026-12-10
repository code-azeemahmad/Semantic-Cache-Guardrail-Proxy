from collections.abc import Iterator

import pytest

from gateway.config import Settings
from gateway.logs import configure_logging


@pytest.fixture(autouse=True)
def safe_logging_after_each_test() -> Iterator[None]:
    """A test that turns LOG_PROMPTS on, or points logs at its own stream, must not leak
    that into later tests (the AT-4 log scan would then fail for unrelated reasons)."""
    yield
    configure_logging(Settings(_env_file=None, log_prompts=False))  # type: ignore[call-arg]
