import json
from types import SimpleNamespace

import pytest

from scripts import nightly_budget
from scripts.embed_eval.translate import Clients, cost
from scripts.machine_translate import BulkTranslation, DEFAULT_MODEL
from scripts.nightly import tool


def test_subscription_translation(monkeypatch):
    def invoke(cmd, **kwargs):
        assert cmd[:4] == ["omp", "--print", "--model", "openai-codex/gpt-6.1-sol"]
        assert "--no-tools" in cmd
        assert kwargs["input"] == "Salve"
        return SimpleNamespace(stdout='{"items":[{"n":1,"translation":"Hello"}]}')

    monkeypatch.setattr("subprocess.run", invoke)
    result, usage = Clients().call(DEFAULT_MODEL, "Translate", "Salve", BulkTranslation)
    assert result.items[0].translation == "Hello"
    assert cost([usage]) == 0


def test_usage_windows(monkeypatch):
    reports = [{"provider": "openai-codex", "limits": [
        {"window": {"id": key, "resetsAt": 123000}, "amount": {"usedFraction": value}}
        for key, value in [("7d", 0.2), ("5h", 0.1)]]}]

    def invoke(cmd, **kwargs):
        assert cmd == ["omp", "usage", "--provider", "openai-codex", "--json"]
        return SimpleNamespace(stdout=json.dumps({"reports": reports}))

    monkeypatch.setattr("subprocess.run", invoke)
    assert nightly_budget.probe() == {
        "five_hour": {"utilization": 0.1, "resets_at": 123},
        "seven_day": {"utilization": 0.2, "resets_at": 123}}
    reports.clear()
    with pytest.raises(RuntimeError):
        nightly_budget.probe()


@pytest.mark.parametrize("command", [
    "claude -p", "git -C .claude/worktrees/nightly-mt commit --amend",
    "date > scripts/nightly/run.sh",
    "uv --directory .claude/worktrees/nightly-mt run python -m scripts.machine_translate translate W",
])
def test_denied_commands(command, monkeypatch):
    monkeypatch.setattr("subprocess.call", lambda *a, **kw: pytest.fail("executed"))
    with pytest.raises(PermissionError):
        tool.run({"command": command})
