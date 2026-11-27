"""Config registries saved as "UTF-8 with BOM" must still load.

Windows PowerShell 5.1 ``Out-File -Encoding utf8`` / ``Set-Content -Encoding
UTF8`` and Notepad's "UTF-8 with BOM" prepend EF BB BF. ``json.loads`` rejects
that with "Unexpected UTF-8 BOM", so both readers of ``local_ai/config/*.json``
decode as ``utf-8-sig``.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from local_ai.config import validate_profiles
from local_ai.shared import config_loader

BOM = b"\xef\xbb\xbf"


def _write_bom_json(path: Path, data: dict) -> None:
    path.write_bytes(BOM + json.dumps(data, ensure_ascii=False).encode("utf-8"))


def test_load_config_accepts_bom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_bom_json(tmp_path / "models.json", {"m": {"note": "測試"}})
    monkeypatch.setattr(config_loader, "CONFIG_DIR", tmp_path)

    assert config_loader.load_config("models") == {"m": {"note": "測試"}}


def test_load_config_still_reports_invalid_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "models.json").write_bytes(BOM + b"{not json")
    monkeypatch.setattr(config_loader, "CONFIG_DIR", tmp_path)

    with pytest.raises(config_loader.ConfigError, match="invalid JSON"):
        config_loader.load_config("models")


def test_validate_profiles_accepts_bom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bom_json(tmp_path / "models.json", {"m": {}})
    monkeypatch.setattr(validate_profiles, "CONFIG_DIR", tmp_path)

    issues: list[dict[str, str]] = []
    assert validate_profiles._load_json("models", issues) == {"m": {}}
    assert issues == []
