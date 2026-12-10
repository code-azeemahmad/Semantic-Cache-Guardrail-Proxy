from typing import Any


def events_of(logs: list[dict[str, Any]]) -> list[str]:
    """Logged event names, without the access line every request writes."""
    return [entry["event"] for entry in logs if entry["event"] != "request_completed"]
