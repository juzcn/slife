"""The one clock.

Everything slife writes down happens at a time, and those times have to be
comparable — a run's `created_at` against its `completed_at`, a daemon record
against the claim that names it, a `created_at` range query against the index
over that column.  Letting each writer spell the format out is how that quietly
stops being true: a single `+00:00` or a microsecond precision among local
seconds-precision strings breaks both lexicographic ordering and any bound that
falls inside the same second.

**Local time with an explicit offset, seconds precision.**  Local, because these
are timestamps a person reads and compares against the clock on the wall — "when
did I ask that" is not a question UTC answers helpfully.  With an offset,
because a bare local string is ambiguous the moment two machines in different
zones write to the same store.  Seconds, because nothing here needs more, and
coarser precision makes two events in the same second compare equal rather than
merely close — which is what a reader assumes anyway.

**What a reader is shown is the same format cut to the minute** (`shown`): the
one display spelling, so a time a model or a person reads has one shape
wherever it appears.

The convention is kept because the stored databases already use this schema,
and the time-window queries should compare correctly against the rows written
here.
"""

from __future__ import annotations

from datetime import datetime


def at(moment: datetime) -> str:
    """A given moment, written the way everything here writes time.

    The callers are `slife.helpers.timeutil`, which takes a bound a model wrote
    — `+00:00`, a bare `Z`, whatever the provider's clock said — and has to put
    it back into the local-offset form the `created_at` column holds, and the
    stores and the schedule, which present a moment they were handed.  A time
    converted anywhere else would be the same string shape written twice, which
    is the drift this module exists to prevent.
    """
    return moment.astimezone().isoformat(timespec="seconds")


def now() -> str:
    """The current wall clock, as `YYYY-MM-DDTHH:MM:SS+HH:MM`."""
    return at(datetime.now())


def shown(stamp: str) -> str:
    """A recorded moment as a reader sees it: `YYYY-MM-DDTHH:MM+HH:MM`.

    **The one display spelling of time.**  The stored form keeps its seconds
    (`at`, `now`) for the reasons this module's docstring gives; a reader —
    a person or a model shown a time — needs the minute, and the offset stays
    so two zones' memories read on one scale.  Each reader that cut the string
    itself would be a second format waiting to drift, so the cut is made here
    and every display calls this.  Empty stays empty; a string that is not a
    moment is returned as it stands.
    """
    if not stamp:
        return ""
    try:
        return datetime.fromisoformat(stamp).isoformat(timespec="minutes")
    except ValueError:
        return stamp
