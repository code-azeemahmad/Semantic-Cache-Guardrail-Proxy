"""Store errors shared by the auth caches and directories."""


class StoreUnavailableError(Exception):
    """A store could not answer (connection, timeout, protocol error)."""


class DirectoryDataError(StoreUnavailableError):
    """Postgres answered, but with a row the gateway cannot use (e.g. an invalid policy).

    Still a 503 for that caller (a subclass, so existing handlers apply), but not an outage:
    it never arms the directory backoff and never serves a stale entry (ADR-017)."""
