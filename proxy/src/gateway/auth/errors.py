"""Store errors shared by the auth caches and directories."""


class StoreUnavailableError(Exception):
    """A store could not answer (connection, timeout, protocol error)."""
