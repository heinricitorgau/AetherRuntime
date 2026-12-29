"""Tests for local_ai.release.sync_portable_release file selection."""
from __future__ import annotations

from local_ai.release.sync_portable_release import iter_source_candidates


def test_license_ships_with_the_portable_release() -> None:
    # The MIT License requires the notice to accompany every copy.
    files, _ = iter_source_candidates()
    assert "LICENSE" in files
