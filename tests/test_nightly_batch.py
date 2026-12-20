import json
from datetime import datetime

import httpx
import pytest

from scripts.machine_translate import BulkTranslation
from scripts.nightly import batch, tool


@pytest.fixture
def night(monkeypatch, tmp_path):
    monkeypatch.setattr(batch, "ROOT", tmp_path)
    monkeypatch.setattr(batch, "STATE", tmp_path / ".git/nightly-batches")
    monkeypatch.setattr(tool, "ROOT", tmp_path)
    monkeypatch.setenv("NIGHTLY_BATCH_DATE", "2026-12-18")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(batch.time, "sleep", lambda seconds: None)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/nightly-batch-date").write_text("2026-12-18")
    class Clock:
        @staticmethod
        def now(tz):
            return datetime(2026, 12, 19, 1, tzinfo=tz)
    monkeypatch.setattr(batch, "datetime", Clock)
    return tmp_path


def test_reserve(night):
    path = batch.state_path("w")
    with pytest.raises(RuntimeError, match="budget"):
        batch.reserve(path, "w", "x", batch.LIMIT + 1)
    with pytest.raises(RuntimeError, match="window"):
        batch.reserve(path, "w", "x", 1, datetime(2026, 12, 19, 22))
    assert batch.reserve(path, "w", "x", batch.LIMIT) is None
    with pytest.raises(RuntimeError, match="Unconfirmed"):
        batch.reserve(path, "w", "x", 1)
    with pytest.raises(RuntimeError, match="budget"):
        batch.reserve(batch.state_path("other"), "other", "y", 1)


def test_batch_resume(night, monkeypatch):
    posts = []
    pending = True

    def handle(req):
        assert req.headers["authorization"] == "Bearer test"
        path = req.url.path
        if req.method == "POST":
            posts.append(path)
        if path == "/v1/files":
            assert b'gpt-6.1-sol' in req.content and b'json_schema' in req.content
            return httpx.Response(200, json={"id": "file-1"})
        if path == "/v1/batches":
            assert json.loads(req.content) == {"input_file_id": "file-1",
                "endpoint": "/v1/chat/completions", "completion_window": "24h"}
            return httpx.Response(200, json={"id": "batch-1"})
        if path == "/v1/batches/batch-1":
            return httpx.Response(200, json={"status": "in_progress" if pending else "completed",
                                             "output_file_id": "file-2"})
        assert path == "/v1/files/file-2/content"
        return httpx.Response(200, text="\n".join(json.dumps({
            "custom_id": k, "response": {"status_code": 200, "body": {
                "result": k, "usage": {"prompt_tokens": 10, "completion_tokens": 3}}}})
            for k in ["b", "a"]))

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        args = (http, "work", "Translate", {"a": "A", "b": "B"}, BulkTranslation)
        with pytest.raises(RuntimeError, match="Batch pending"):
            batch.collect(*args)
        pending = False
        monkeypatch.delenv("NIGHTLY_BATCH_DATE")
        replies = batch.collect(*args)
        assert replies["a"]["result"] == "a"
        assert posts == ["/v1/files", "/v1/batches"]
        assert json.loads(batch.state_path("work").read_text())["reserved"] == 50


def test_tool_requires_batch(night, monkeypatch):
    monkeypatch.setattr(tool, "permitted", lambda *args: True)
    monkeypatch.setattr(tool.subprocess, "call", lambda argv, **kw: argv)
    cmd = "uv --directory .claude/worktrees/nightly-mt run python -m scripts.machine_translate translate W --model "
    for model in ("sol", "local-sol"):
        with pytest.raises(PermissionError):
            tool.run({"command": cmd + model})
    assert tool.run({"command": cmd + "batch-sol"})[-1] == "batch-sol"
