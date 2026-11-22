"""Test helpers for the real JobRunner."""

from __future__ import annotations


def park_background_jobs(monkeypatch) -> None:
    """Keep every submitted delegation unsettled until the test settles it.

    The real ``JobRunner._run`` fails fast in a temp home (no git repo, so
    worktree creation exits 128) and that failure releases the chain
    reservation. Tests that assert "specialist busy" then race the
    background job: on a loaded machine (parallel workers) the release
    lands before the next request and the 409 becomes a 200. Parking
    ``_run`` makes the reservation's lifetime the test's to end.
    """
    import asyncio

    from sweave.runtime.job_runner import JobRunner

    async def _parked(self, delegation, trace):  # noqa: ARG001
        await asyncio.Event().wait()

    monkeypatch.setattr(JobRunner, "_run", _parked)

