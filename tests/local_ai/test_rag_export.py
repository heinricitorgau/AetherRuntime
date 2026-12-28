"""Tests for local_ai.shared.rag_export file-name collisions."""
from __future__ import annotations

from pathlib import Path

import pytest

from local_ai.shared.rag_export import export_problems


def test_distinct_ids_sharing_a_sanitized_name_are_refused(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    with pytest.raises(ValueError, match="a_b.md"):
        export_problems([("a b", "first"), ("a/b", "second")], docs_dir=docs, rebuild_index=False)
    # Validated before writing: neither prompt is half-exported.
    assert not docs.exists() or not any(docs.iterdir())


def test_ids_differing_only_in_case_are_refused(tmp_path: Path) -> None:
    # One file on Windows/macOS default filesystems, so one prompt would be lost.
    with pytest.raises(ValueError, match="'T1'"):
        export_problems([("t1", "lower"), ("T1", "upper")], docs_dir=tmp_path, rebuild_index=False)


def test_repeated_id_is_still_an_idempotent_overwrite(tmp_path: Path) -> None:
    written = export_problems([("p1", "old"), ("p1", "new")], docs_dir=tmp_path, rebuild_index=False)

    assert len(written) == 2
    assert (tmp_path / "p1.md").read_text(encoding="utf-8") == "new\n"


def test_empty_prompt_does_not_claim_a_file_name(tmp_path: Path) -> None:
    written = export_problems([("a b", ""), ("a/b", "kept")], docs_dir=tmp_path, rebuild_index=False)

    assert [p.name for p in written] == ["a_b.md"]
    assert (tmp_path / "a_b.md").read_text(encoding="utf-8") == "kept\n"
