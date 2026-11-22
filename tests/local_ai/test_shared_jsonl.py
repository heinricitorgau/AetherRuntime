"""Round-trip tests for local_ai.shared.jsonl."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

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


def test_read_accepts_utf8_bom(tmp_path: Path) -> None:
    # Windows PowerShell 5.1 (`Out-File -Encoding utf8`) and Notepad's
    # "UTF-8 with BOM" both prepend U+FEFF, which json.loads rejects.
    path = tmp_path / "bom.jsonl"
    path.write_bytes(b"\xef\xbb\xbf" + '{"text": "測試"}\n{"id": 2}\n'.encode())

    assert read_jsonl(path) == [{"text": "測試"}, {"id": 2}]


def test_read_names_file_and_line_of_a_bad_record(tmp_path: Path) -> None:
    path = tmp_path / "broken.jsonl"
    path.write_text('{"id": 1}\n\n{"id": 2,}\n', encoding="utf-8")

    with pytest.raises(json.JSONDecodeError) as excinfo:
        read_jsonl(path)

    message = str(excinfo.value)
    assert f"{path}:3" in message
