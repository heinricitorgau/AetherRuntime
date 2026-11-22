"""JSONL file I/O utilities."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Return all non-empty lines of a JSONL file as parsed dicts.

    The file is decoded as ``utf-8-sig`` so a leading byte-order mark — what
    Windows PowerShell 5.1 ``Out-File -Encoding utf8`` and Notepad's "UTF-8
    with BOM" write — is dropped instead of making the first record
    unparseable. A malformed record raises :class:`json.JSONDecodeError` whose
    message starts with ``<path>:<line>:`` so the bad line can be found in a
    file of thousands.
    """
    records: list[dict[str, Any]] = []
    text = path.read_text(encoding="utf-8-sig")
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise json.JSONDecodeError(
                f"{path}:{lineno}: {exc.msg}", exc.doc, exc.pos
            ) from exc
    return records


def write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    """Write records as newline-delimited JSON, one record per line.

    Every record, including the last, is terminated by a newline so that a
    later :func:`append_jsonl` on the same file starts on a fresh line instead
    of being glued onto the final record. An empty *records* list produces an
    empty file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records),
        encoding="utf-8",
    )


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    """Append a single record to a JSONL file, creating it if necessary."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    """Backward-compatible alias for read_jsonl()."""
    return read_jsonl(path)
