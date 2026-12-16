"""Text-preservation tests for local_ai.ingest.html_cleaner."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from local_ai.ingest.chunker import chunk_html
from local_ai.ingest.html_cleaner import clean_html


def _body(tmp_path: Path, markup: str) -> str:
    src = tmp_path / "page.html"
    src.write_text(f"<html><body>{markup}</body></html>", encoding="utf-8")
    cleaned = clean_html(src).read_text(encoding="utf-8")
    return cleaned.split("<body>\n", 1)[1].split("\n</body>", 1)[0]


@pytest.mark.parametrize("void", ['<input type="checkbox">', '<input type="checkbox"/>'])
def test_void_input_does_not_swallow_the_rest_of_the_page(tmp_path: Path, void: str) -> None:
    body = _body(tmp_path, f"<p>before</p>{void}<h2>Chapter 2</h2><p>after</p>")
    assert "<p>before</p>" in body
    assert "<h2>Chapter 2</h2>" in body
    assert "<p>after</p>" in body


def test_void_input_inside_a_form_does_not_extend_the_stripped_subtree(tmp_path: Path) -> None:
    body = _body(tmp_path, "<form>label <input> text</form><p>after</p>")
    assert body == "<p>after</p>"


def test_spaces_around_inline_tags_are_kept(tmp_path: Path) -> None:
    body = _body(tmp_path, "<p>Use <strong>malloc</strong>  to\n get <a href='x'>memory</a>, ok</p>")
    assert body == "<p>Use <strong>malloc</strong> to get memory, ok</p>"


def test_no_space_is_invented_inside_a_word(tmp_path: Path) -> None:
    assert _body(tmp_path, "<p>x<em>i</em>+1</p>") == "<p>x<em>i</em>+1</p>"


def test_br_separates_words_and_pre_lines(tmp_path: Path) -> None:
    assert _body(tmp_path, "<p>int a<br>int b</p>") == "<p>int a int b</p>"
    assert _body(tmp_path, "<pre>int a;<br>int b;</pre>") == "<pre>int a;\nint b;</pre>"


def test_layout_whitespace_between_blocks_is_not_kept(tmp_path: Path) -> None:
    body = _body(tmp_path, "\n  <ul>\n    <li> one </li>\n    <li></li>\n  </ul>\n  <p>\n  two\n  </p>\n")
    assert body == "<ul>\n<li>one</li>\n</ul>\n\n<p>two</p>"


def test_pre_indentation_is_untouched(tmp_path: Path) -> None:
    body = _body(tmp_path, "<pre>    if (x)\n        y();  \n</pre>")
    assert body == "<pre>    if (x)\n        y();  \n</pre>"


def test_chunker_sees_separate_words(tmp_path: Path) -> None:
    src = tmp_path / "book.html"
    src.write_text("<p>Use <strong>malloc</strong> to get memory</p>", encoding="utf-8")
    chunks = json.loads(chunk_html(clean_html(src)).read_text(encoding="utf-8"))
    assert [c["content"] for c in chunks] == ["Use malloc to get memory"]
