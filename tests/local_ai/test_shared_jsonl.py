"""Round-trip tests for local_ai.shared.jsonl."""
from __future__ import annotations

from pathlib import Path

from local_ai.shared.jsonl import append_jsonl, read_jsonl, write_jsonl


def test_append_after_write_keeps_records_separate(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    write_jsonl(path, [{"id": 1}, {"id": 2}])
    append_jsonl(path, {"id": 3})

    assert read_jsonl(path) == [{"id": 1}, {"id": 2}, {"id": 3}]


def test_write_terminates_every_line(tmp_path: Path) -> None:
    path = tmp_path / "out.jsonl"
    write_jsonl(path, [{"text": "測試"}])

    raw = path.read_bytes()
    assert raw.endswith(b"\n")
    assert read_jsonl(path) == [{"text": "測試"}]


def test_write_empty_list_gives_empty_file(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "empty.jsonl"
    write_jsonl(path, [])

    assert path.read_text(encoding="utf-8") == ""
    assert read_jsonl(path) == []
