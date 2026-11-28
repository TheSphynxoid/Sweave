"""Record stamps name their instant (docs/GOTCHAS.md, sweave-web UI #8).

The server keeps naive server-local datetimes in memory; what it writes
to disk and sends to the browser carries the UTC offset, so a browser in
another zone reads the same instant. Old naive strings still parse.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from sweave.runtime.delegation_store import Delegation
from sweave.timestamps import parse_stamp, stamp


def test_stamp_carries_an_offset_that_names_the_same_instant():
    moment = datetime(2026, 11, 26, 1, 23, 35)
    text = stamp(moment)
    parsed = datetime.fromisoformat(text)
    assert parsed.tzinfo is not None
    assert parsed == moment.astimezone()


def test_parse_stamp_returns_naive_server_local_time():
    moment = datetime(2026, 11, 26, 1, 23, 35)
    assert parse_stamp(stamp(moment)) == moment
    # A stamp written in another zone lands on the same local instant.
    elsewhere = moment.astimezone(timezone(timedelta(hours=5, minutes=30)))
    assert parse_stamp(elsewhere.isoformat()) == moment
    assert parse_stamp(moment.astimezone(UTC).isoformat()) == moment


def test_old_naive_strings_still_parse_unchanged():
    assert parse_stamp("2026-11-26T01:23:35") == datetime(2026, 11, 26, 1, 23, 35)
    assert parse_stamp("2026-11-26").date().isoformat() == "2026-11-26"


def test_a_delegation_record_sends_offsets_and_reads_back_naive():
    started = datetime(2026, 11, 26, 9, 0, 0)
    record = Delegation(
        delegation_id="d1", task_id="t1", agent="backend", task="x",
        created_at=started, updated_at=started, started_at=started,
    )
    wire = record.to_dict()
    for key in ("created_at", "updated_at", "started_at"):
        assert datetime.fromisoformat(wire[key]).tzinfo is not None
    back = Delegation.from_dict(wire)
    assert back.started_at == started
    assert back.started_at.tzinfo is None
    # In-memory comparisons with the server clock keep working.
    assert (datetime.now() - back.started_at).total_seconds() > 0


def test_a_record_written_before_the_change_still_loads():
    record = Delegation(delegation_id="d1", task_id="t1", agent="backend", task="x")
    old = record.to_dict()
    old["created_at"] = "2026-11-26T09:00:00"
    old["updated_at"] = "2026-11-26T09:00:00.123456"
    back = Delegation.from_dict(old)
    assert back.created_at == datetime(2026, 11, 26, 9, 0, 0)
    assert back.updated_at.tzinfo is None
