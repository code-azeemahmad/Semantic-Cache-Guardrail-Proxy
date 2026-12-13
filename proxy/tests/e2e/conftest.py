"""E2E fixtures: the integration suite's Postgres container and migrated engine."""

from tests.integration.conftest import database_url, engine

__all__ = ["database_url", "engine"]
