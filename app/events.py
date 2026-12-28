"""Turn a raw queue message into a clean event, or a rejection. This is pure: no DB, no queue."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timezone, timedelta
from typing import Any, Literal

REGISTRATION_RE = re.compile(r"SYN-\d{6}")
MALAYSIA_TIME = timezone(timedelta(hours=8))

EVENT_KINDS: dict[str, Literal["upsert", "struck_off"]] = {
    "company-upserted": "upsert",
    "company-struck-off": "struck_off"
}

@dataclass(frozen=True)
class Event:
    kind: Literal["upsert", "struck_off"]
    registration_number: str # normalised, e.g. "SYN-001777"
    updated_at: datetime | None # timezone-aware, in UTC; None if the source gave none/unusable
    name: str | None = None
    nature_of_business: str | None = None
    industry: str | None = None
    state: str | None = None

@dataclass(frozen=True)
class Rejected:
    reason: str

def parse_event(body: bytes) -> Event | Rejected:
    """Parse one message body. Must never raise, whatever the input."""
    # 1: bytes -> JSON object. Anything else is rejected, never raised.
    try:
        raw = json.loads(body)
    except (ValueError, TypeError):
        return Rejected("not valid JSON")
    if not isinstance(raw, dict):
        return Rejected("not a JSON object")

    
    # 2: event type: An unknown type is rejected rather than guessed at.
    event_type = raw.get("type")
    # isinstance first: dict.get() raises TypeError on an unhashable key such as a list
    kind = EVENT_KINDS.get(event_type) if isinstance(event_type, str) else None
    if kind is None:
        return Rejected(f"unknown event type: {event_type!r}")
    
    # 3: Registration number is important
    registration_number = _normalise_registration(raw.get("registrationNumber"))
    if registration_number is None:
        return Rejected("bad registration number")

    # 4: from here on, bad data never rejects the message: the company still exists.
    updated_at = _parse_timestamp(raw.get("updatedAt"))

    if kind == "struck_off":
        return Event(kind, registration_number, updated_at)

    data = raw.get("data")
    if not isinstance(data, dict):
        data = {}
    return Event(
        kind,
        registration_number,
        updated_at,
        name=_clean_text(data.get("companyName")),
        nature_of_business=_clean_text(data.get("natureOfBusiness")),
        industry=_clean_text(data.get("industry")),
        state=_clean_state(data.get("state")),
    )

def _normalise_registration(value: Any) -> str | None:
    """e.g.: ' syn-001777 ' -> 'SYN-001777'. None if it isn't a valid registration number."""
    if not isinstance(value, str):
        return None
    candidate = value.strip().upper()
    return candidate if REGISTRATION_RE.fullmatch(candidate) else None

def _clean_text(value: Any) -> str | None:
    """Trim a string; empty, blank or non-string values become None."""
    if not isinstance(value, str):
        return None
    return value.strip() or None

def _clean_state(value: Any) -> str | None:
    """e.g.: 'KUALA LUMPUR' / 'kuala lumpur' -> 'Kuala Lumpur'."""
    text = _clean_text(value)
    return text.title() if text else None

def _parse_timestamp(value: Any) -> datetime | None:
    """ Return a timezone-aware UTC datetime, or None if the value is unusable. Never raises.

    Accepts ISO 8601 with an offset or "Z", naive ISO (assumed Malaysia time, +08:00),
    and also epoch milliseconds."""
    # bool is a subclass of int, so True would otherwise be read as 1 ms after 1970.
    if isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000, UTC)
        except (OverflowError, OSError, ValueError): #absurd values, NaN, infinity
            return None

    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError: # "", "yesterday", anything not ISO
            return None
        if parsed.tzinfo is None:
            #.replace attaches a zone without moving the clock. .astimezone would assume
            # the machine's local zone, which differs between laptops and servers.
            parsed = parsed.replace(tzinfo=MALAYSIA_TIME)
        return parsed.astimezone(UTC)

    return None
