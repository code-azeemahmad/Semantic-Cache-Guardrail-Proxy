"""Operator CLIs (scripts/seed.py, scripts/create_key.py): argument and config checks that
fail before any database call, with fixed messages and exit codes."""

import io
import uuid

import pytest

from gateway import provisioning
from gateway.config import Settings
from gateway.provisioning import (
    DATABASE_UNAVAILABLE,
    EXIT_FAILED,
    EXIT_USAGE,
    NewKey,
    create_key_main,
    seed_main,
)
from tests.fakes.auth import TEST_PEPPER

DEAD_POSTGRES = "postgresql+asyncpg://u:hunter2-password@127.0.0.1:1/db"


def settings(**values: str) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg, arg-type]


def run(main: object, argv: list[str], cfg: Settings) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(argv, settings=cfg, out=out, err=err)  # type: ignore[operator]
    return code, out.getvalue(), err.getvalue()


def test_seed_without_database_url_fails_with_fixed_text() -> None:
    code, out, err = run(seed_main, [], settings())
    assert (code, out) == (EXIT_FAILED, "")
    assert err == "error: DATABASE_URL is not set\n"


def test_create_key_needs_the_pepper() -> None:
    code, out, err = run(
        create_key_main, ["--tenant", "demo"], settings(database_url=DEAD_POSTGRES)
    )
    assert (code, out, err) == (EXIT_FAILED, "", "error: API_KEY_PEPPER is not set\n")


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--name", "Not Valid!"], "error: tenant name has an unsupported format\n"),
        (["--name", ""], "error: tenant name has an unsupported format\n"),
    ],
)
def test_seed_rejects_bad_names_before_touching_the_database(argv: list[str], message: str) -> None:
    code, out, err = run(seed_main, argv, settings(database_url=DEAD_POSTGRES))
    assert (code, out, err) == (EXIT_USAGE, "", message)


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--tenant", "UPPER"], "error: tenant name has an unsupported format\n"),
        (["--tenant", "demo", "--name", ""], "error: key name must be 1-100 characters\n"),
        (["--tenant", "demo", "--name", "x" * 101], "error: key name must be 1-100 characters\n"),
    ],
)
def test_create_key_rejects_bad_names_before_touching_the_database(
    argv: list[str], message: str
) -> None:
    cfg = settings(database_url=DEAD_POSTGRES, api_key_pepper=TEST_PEPPER)
    code, out, err = run(create_key_main, argv, cfg)
    assert (code, out, err) == (EXIT_USAGE, "", message)


def test_create_key_requires_a_tenant() -> None:
    cfg = settings(database_url=DEAD_POSTGRES, api_key_pepper=TEST_PEPPER)
    with pytest.raises(SystemExit) as exc:  # argparse's own usage error
        run(create_key_main, [], cfg)
    assert exc.value.code == EXIT_USAGE


def test_malformed_database_url_is_fixed_text_without_the_url() -> None:
    code, _, err = run(seed_main, [], settings(database_url="not a url://hunter2-password"))
    assert (code, err) == (EXIT_FAILED, "error: DATABASE_URL is invalid\n")


@pytest.mark.parametrize("main", [seed_main, create_key_main])
def test_unreachable_database_is_fixed_text_without_secrets(main: object) -> None:
    cfg = settings(database_url=DEAD_POSTGRES, api_key_pepper=TEST_PEPPER)
    code, out, err = run(main, ["--tenant", "demo"] if main is create_key_main else [], cfg)
    assert (code, out) == (EXIT_FAILED, "")
    assert err == f"error: {DATABASE_UNAVAILABLE}\n"
    assert "hunter2" not in err


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:hunter2-password@127.0.0.1:1/db",  # no async driver
        "postgresql+asyncpg://u:hunter2-password@127.0.0.1:1/db?sslmode=require",
        "postgresql+asyncpg://u:hunter2-password@127.0.0.1:99999/db",
        "sqlite+aiosqlite:///hunter2-password.db",
    ],
)
def test_unusual_database_urls_end_in_fixed_text_not_a_traceback(url: str) -> None:
    code, out, err = run(seed_main, [], settings(database_url=url))
    assert (code, out) == (EXIT_FAILED, "")
    assert err in {f"error: {DATABASE_UNAVAILABLE}\n", "error: DATABASE_URL is invalid\n"}
    assert "hunter2" not in err


class ClosedPipe(io.StringIO):
    def write(self, text: str) -> int:
        raise BrokenPipeError


def test_key_that_cannot_be_printed_is_reported_for_revocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key_id = uuid.uuid4()

    async def fake_sessions(_url: str, _work: object) -> NewKey:
        return NewKey(key_id, "sk-abcde", "sk-" + "a" * 43)

    monkeypatch.setattr(provisioning, "_with_sessions", fake_sessions)
    err = io.StringIO()
    cfg = settings(database_url=DEAD_POSTGRES, api_key_pepper=TEST_PEPPER)

    code = create_key_main(["--tenant", "demo"], settings=cfg, out=ClosedPipe(), err=err)

    assert code == EXIT_FAILED
    assert str(key_id) in err.getvalue() and "revoke" in err.getvalue()
    assert "a" * 43 not in err.getvalue()


def test_new_key_repr_hides_the_plaintext() -> None:
    assert "a" * 43 not in repr(NewKey(uuid.uuid4(), "sk-abcde", "sk-" + "a" * 43))
