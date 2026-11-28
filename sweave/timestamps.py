"""Record timestamps: what a stored or sent stamp means.

The question this answers: which instant does a timestamp string name?
The server keeps its datetimes naive, in the server's local time, and
every Python comparison relies on that (``datetime.now() - started``).
A naive string sent to a browser is read in the *browser's* zone, so a
laptop one hour east of the box saw every relative time off by an hour
(docs/GOTCHAS.md, sweave-web UI #8).

Owner: this module. Writers serialize with :func:`stamp`, which adds
the server's UTC offset; readers parse with :func:`parse_stamp`, which
turns an offset-carrying stamp back into naive server-local time. In
memory nothing changes; on disk and on the wire every stamp names its
instant. Old naive strings still parse unchanged, so no migration is
needed and a record may hold both forms while it is rewritten.
"""

from __future__ import annotations

from datetime import datetime


def stamp(moment: datetime | None = None) -> str:
    """ISO stamp with its UTC offset. Naive means server-local time."""
    moment = moment if moment is not None else datetime.now()
    return moment.astimezone().isoformat()


def parse_stamp(value: str) -> datetime:
    """Parse an ISO stamp into naive server-local time.

    Raises ``ValueError`` like :meth:`datetime.fromisoformat`.
    """
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed
