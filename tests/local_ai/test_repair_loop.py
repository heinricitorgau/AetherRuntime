from __future__ import annotations

from local_ai.repair_loop import DEFAULT_MAX_RETRIES, run_repair_loop


def test_repair_loop_stops_after_max_retries() -> None:
    calls = {"count": 0}

    def generate(_: str) -> str:
        calls["count"] += 1
        return "bad answer"

    def check(answer: str, user_text: str) -> dict[str, object]:
        return {"ok": False, "score": 0.1, "issues": ["still bad"], "suggestions": []}

    result = run_repair_loop("question", generate, check, max_retries=2)
    assert not result["ok"]
    assert result["attempts"] == 2
    assert calls["count"] == 3


def _always_failing_loop() -> tuple[dict[str, object], dict[str, int]]:
    calls = {"count": 0}

    def generate(_: str) -> str:
        calls["count"] += 1
        return "bad answer"

    def check(answer: str, user_text: str) -> dict[str, object]:
        return {"ok": False, "score": 0.1, "issues": ["still bad"], "suggestions": []}

    return run_repair_loop("question", generate, check), calls


def test_repair_loop_falls_back_on_unparseable_env(monkeypatch, capsys) -> None:
    monkeypatch.setenv("CLAW_MAX_REPAIR_RETRIES", "two")
    result, calls = _always_failing_loop()
    assert result["max_retries"] == DEFAULT_MAX_RETRIES
    assert calls["count"] == 1 + DEFAULT_MAX_RETRIES
    assert "CLAW_MAX_REPAIR_RETRIES" in capsys.readouterr().err


def test_repair_loop_treats_blank_env_as_unset(monkeypatch) -> None:
    monkeypatch.setenv("CLAW_MAX_REPAIR_RETRIES", "   ")
    result, _ = _always_failing_loop()
    assert result["max_retries"] == DEFAULT_MAX_RETRIES


def test_repair_loop_reads_env_with_whitespace_and_clamps_negative(monkeypatch) -> None:
    monkeypatch.setenv("CLAW_MAX_REPAIR_RETRIES", " 3 ")
    result, calls = _always_failing_loop()
    assert result["max_retries"] == 3
    assert calls["count"] == 4

    monkeypatch.setenv("CLAW_MAX_REPAIR_RETRIES", "-4")
    result, calls = _always_failing_loop()
    assert result["max_retries"] == 0
    assert result["attempts"] == 0
    assert calls["count"] == 1
