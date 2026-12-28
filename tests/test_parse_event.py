"""Drill 1. Each test pins one rule about the messy feed. Make them all pass."""

import json
from datetime import UTC, datetime
from pathlib import Path 

import pytest

from app.events import Event, Rejected, parse_event

FEED = Path(__file__).parent.parent / "data" / "feed.jsonl"


def msg(**overrides) -> bytes:
    body = {
        "type": "company-upserted",
        "registrationNumber": "SYN-001777",
        "updatedAt": "2026-08-14T09:00:00+08:00",
        "data": {
            "companyName": "Global Maju Packaging Sdn. Bhd.",
            "natureOfBusiness": "Production of rubber gloves for export",
            "state": "Negeri Sembilan",
            "industry": "Manufacturing",
        },
    }
    body.update(overrides)
    return json.dumps({k: v for k, v in body.items() if v != "__drop__"}).encode()

def ok(result) -> Event:
    assert isinstance(result, Event), result
    return result

# --- the happy path; ----------

def test_clean_upsert():
    e = ok(parse_event(msg()))
    assert e.kind == "upsert"
    assert e.registration_number == "SYN-001777"
    assert e.name == "Global Maju Packaging Sdn. Bhd."
    assert e.nature_of_business == "Production of rubber gloves for export"
    assert e.industry == "Manufacturing"
    assert e.state == "Negeri Sembilan"
    assert e.updated_at == datetime(2026, 8, 14, 1, 0, tzinfo=UTC) # 09:00+08:00 -> 01:00Z

# --- things that are not JSON objects -----

def test_truncated_json_is_rejected():
    assert isinstance(parse_event(b'{"type": "company-upserted", "registrationNumber": "SYN-0005'), Rejected)

@pytest.mark.parametrize("body", [b"null", b"[]", b'"hello"', b"42", b"", b"\xff\xfe"])
def test_non_object_bodies_are_rejected_not_raised(body):
    assert isinstance(parse_event(body), Rejected)

# --- registration number ----

@pytest.mark.parametrize("raw", [" SYN-001777 ", "syn-001777", "Syn-001777\n"])
def test_registration_number_is_normalised(raw):
    assert ok(parse_event(msg(registrationNumber=raw))).registration_number == "SYN-001777"

@pytest.mark.parametrize("raw", [None, "", "999", "SYN-12", "SYN-0017777", "ABC-001777", 1777])
def test_bad_registration_number_is_rejected(raw):
    assert isinstance(parse_event(msg(registrationNumber=raw)), Rejected)

def test_missing_registration_number_is_rejected():
    assert isinstance(parse_event(msg(registrationNumber="__drop__")), Rejected)

# ----- updatedAt -------------
 
def test_utc_z_suffix():
    e = ok(parse_event(msg(updatedAt="2026-08-14T01:00:00Z")))
    assert e.updated_at == datetime(2026, 8, 14, 1, 0, tzinfo=UTC)

def test_naive_timestamp_is_assumed_malaysia_time():
    e = ok(parse_event(msg(updatedAt="2026-08-14T09:00:00")))
    assert e.updated_at == datetime(2026, 8, 14, 1, 0, tzinfo=UTC)

def test_epoch_milliseconds():
    e = ok(parse_event(msg(updatedAt=1786671038000)))
    assert e.updated_at == datetime.fromtimestamp(1786671038, UTC)

def test_other_offsets_are_converted_to_utc():
    e = ok(parse_event(msg(updatedAt="2026-08-14T09:00:00+00:00")))
    assert e.updated_at == datetime(2026, 8, 14, 9, 0, tzinfo=UTC)

@pytest.mark.parametrize("raw", ["__drop__", None, "yesterday", ""])
def test_missing_or_garbage_timestamp_keeps_the_company(raw):
    e = ok(parse_event(msg(updatedAt=raw)))
    assert e.updated_at is None
    assert e.registration_number == "SYN-001777"

def test_result_timestamps_are_always_timezone_aware():
    for raw in ["2026-08-14T09:00:00", "2026-08-14T09:00:00Z", 1786671038000]:
        assert ok(parse_event(msg(updatedAt=raw))).updated_at.tzinfo is not None

# --- data payload ------

@pytest.mark.parametrize("raw", ["KUALA LUMPUR", "kuala lumpur", "Kuala Lumpur", " Kuala Lumpur "])
def test_state_is_title_cased_and_trimmed(raw):
    data = {"companyName": "X", "natureOfBusiness": "y", "state": raw, "industry": "Retail"}
    assert ok(parse_event(msg(data=data))).state == "Kuala Lumpur"

def test_pulau_pinang_casing():
    data = {"companyName": "X", "natureOfBusiness": "y", "state": "pulau pinang", "industry": "Retail"}
    assert ok(parse_event(msg(data=data))).state == "Pulau Pinang"


def test_empty_and_null_fields_become_none():
    data = {"companyName": "X", "natureOfBusiness": "  ", "state": None, "industry": ""}
    e = ok(parse_event(msg(data=data)))
    assert (e.nature_of_business, e.state, e.industry) == (None, None, None)
    assert e.name == "X"

def test_partial_data_keeps_what_it_has():
    e = ok(parse_event(msg(data={"companyName": "Only A Name"})))
    assert e.name == "Only A Name"
    assert e.nature_of_business is None

@pytest.mark.parametrize("data", ["companyName=Foo; state=Perak", None, 42, [], "__drop__"])
def test_unusable_data_still_keeps_the_company(data):
    e = ok(parse_event(msg(data=data)))
    assert e.registration_number == "SYN-001777"
    assert (e.name, e.nature_of_business, e.industry, e.state) == (None, None, None, None)

def test_unknown_fields_are_ignored():
    e = ok(parse_event(msg(source="ssm-batch", ingestedBy="partner-api")))
    assert e.kind == "upsert"

def test_non_string_field_values_are_not_trusted():
    data = {"companyName": 123, "natureOfBusiness": ["a"], "state": {"x": 1}, "industry": 4.5}
    e = ok(parse_event(msg(data=data)))
    assert (e.name, e.nature_of_business, e.industry, e.state) == (None, None, None, None)

def test_whitespace_in_text_is_trimmed():
    data = {"companyName": " Padded Sdn. Bhd. ", "natureOfBusiness": " cafes ", "state": "Johor", "industry": "F&B"}
    e = ok(parse_event(msg(data=data)))
    assert (e.name, e.nature_of_business) == ("Padded Sdn. Bhd.", "cafes")

# ---- struck off -------

def test_struck_off():
    e = ok(parse_event(msg(type="company-struck-off", data="__drop__")))
    assert e.kind == "struck_off"
    assert e.registration_number == "SYN-001777"
    assert e.updated_at == datetime(2026, 8, 14, 1, 0, tzinfo=UTC)

def test_unknown_event_type_is_rejected():
    assert isinstance(parse_event(msg(type="company-teleported")), Rejected)

def test_missing_type_is_rejected():
    assert isinstance(parse_event(msg(type="__drop__")), Rejected)

# --- the real feed ----

def test_whole_feed_never_raises_and_yields_2000_companies():
    results = [parse_event(line.encode()) for line in FEED.read_text(encoding="utf-8").splitlines()]
    events = [r for r in results if isinstance(r, Event)]
    assert len(results) == 2518
    assert len(results) - len(events) == 21 # 5 truncate + 6 null + 7 missing registration + 3 malformed registration
    assert len({e.registration_number for e in events}) == 2000 # no company lost, none invented